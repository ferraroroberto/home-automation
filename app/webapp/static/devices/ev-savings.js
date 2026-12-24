/* The Savings sheet (#evSavingsSheet), opened from the car history sheet.
 *
 * Reads GET /api/tesla/savings when it opens and after an input changes, never
 * on a timer: the money saved so far, the break-even date, both cars' cost by
 * category and by month, and every charge with its place, energy, rate and
 * cost. The server does all the arithmetic.
 *
 * An unknown figure shows "Unknown" and the note names the inputs behind it.
 * A charge worked out from the odometer, or priced without a meter reading,
 * says "estimated".
 *
 * Lifecycle (data-state on #evSavingsBody): loading, ready, empty (the car or
 * the purchase date is not set up), error.
 */

'use strict';

import { jsonApi, isAuthRequired } from '../shared/api.js';
import { emptyStateEl } from '../widgets/empty-state.js';
import { fmtClock } from '../shared/format.js';
import { sheet } from '../widgets/sheet.js';
import { rowEl } from '../widgets/row.js';
import { openSettingsSheet } from '../settings/settings.js';
import { savingsInputLabel } from './ev-savings-settings.js';
import { createSavingsChart, loadChartJs, restyleSavingsChart, setSavingsData } from '../energy/charts.js';

const FIRST_CHARGES = 10;
// Twelve pairs of bars fit a phone-width chart.
const CHART_MONTHS = 12;
const CATEGORY_LABELS = { energy: 'Energy', insurance: 'Insurance', maintenance: 'Maintenance', road_tax: 'Road tax' };
const PLACES = {
  home: { label: 'Home', glyph: 'house' },
  supercharger: { label: 'Supercharger', glyph: 'zap' },
  other: { label: 'Other charger', glyph: 'plug-zap' },
  unknown: { label: 'Place unknown', glyph: 'plug-zap' },
  odometer: { label: 'Before recording', glyph: 'car' },
};

// What the totals miss that is not an input of the owner's.
const GAP_LABELS = {
  supercharger_bill: 'a Supercharger bill',
  supercharger_currency: 'a Supercharger bill in another currency',
};

const $ = (id) => document.getElementById(id);

let chart = null;
let data = null;
let showAll = false;
let loadSeq = 0;

const savingsSheet = sheet($('evSavingsSheet'), {
  model: 'instant',
  closeButton: $('evSavingsClose'),
  doneButton: $('evSavingsDone'),
});

function money(value, digits) {
  if (value == null) return 'Unknown';
  return new Intl.NumberFormat('en-GB', {
    style: 'currency', currency: data.currency, minimumFractionDigits: digits, maximumFractionDigits: digits,
  }).format(value);
}

function fmtRate(value) {
  return value == null ? 'rate unknown' : money(value, 3) + '/kWh';
}

function fmtDate(iso, options) {
  return new Date(iso + 'T00:00:00').toLocaleDateString([], options || { day: 'numeric', month: 'short', year: 'numeric' });
}

function breakEvenText(breakEven) {
  if (breakEven.state === 'projected') return fmtDate(breakEven.date, { month: 'short', year: 'numeric' });
  return { reached: 'Reached', not_at_this_rate: 'Not at this rate' }[breakEven.state] || 'Unknown';
}

function showNote(node) {
  $('evSavingsNote').replaceChildren(node);
  $('evSavingsNote').hidden = false;
  $('evSavingsData').hidden = true;
}

function setState(state) {
  $('evSavingsBody').dataset.state = state;
}

function captionText() {
  const parts = ['Since ' + fmtDate(data.since)];
  if (data.up_front_eur != null) parts.push(money(data.up_front_eur, 0) + ' extra paid up front');
  if (data.estimated) parts.push('partly estimated');
  return parts.join(' · ');
}

// What the totals leave out, by the input that would complete them.
function gapsText() {
  const lines = [];
  if (data.missing.length) lines.push('Not known yet: ' + data.missing.map(function (key) { return GAP_LABELS[key] || savingsInputLabel(key); }).join(', ') + '.');
  const left = Object.keys(CATEGORY_LABELS).filter(function (c) { return !data.counted.includes(c); });
  if (left.length && data.saved_eur != null) {
    lines.push('Left out of the totals for both cars: ' +
      left.map(function (c) { return CATEGORY_LABELS[c].toLowerCase(); }).join(', ') + '.');
  }
  if (data.unpriced_charges) lines.push('Charges with no energy reading, not counted: ' + data.unpriced_charges + '.');
  return lines.join(' ');
}

// Where the Supercharger prices stand: a failed or refused import is never "no charges".
function billsText(status) {
  if (status.state === 'ok') {
    return 'Supercharger bills: ' + (status.charges ? status.charges + ' from the Tesla account' : 'none on the account') +
      ', checked ' + new Date(status.checked_at * 1000).toLocaleDateString([], { day: 'numeric', month: 'short' }) + '.';
  }
  if (status.state === 'scope_missing') {
    return 'Supercharger bills: scope missing. Log in to Tesla again to allow charging history.';
  }
  if (status.state === 'never') return 'Supercharger bills: not imported yet.';
  return 'Supercharger bills: the last import failed.';
}

function tableRow(label, figures, total) {
  const tr = document.createElement('tr');
  if (total) tr.className = 'ev-savings-total';
  const th = document.createElement('th');
  th.scope = 'row';
  th.textContent = label;
  tr.appendChild(th);
  figures.forEach(function (figure) {
    const td = document.createElement('td');
    td.textContent = money(figure, 0);
    if (figure == null) td.className = 'muted';
    tr.appendChild(td);
  });
  return tr;
}

function renderTable() {
  const rows = Object.keys(CATEGORY_LABELS).map(function (name) {
    const c = data.categories[name];
    return tableRow(CATEGORY_LABELS[name], [c.ev, c.old, c.saved]);
  });
  rows.push(tableRow('Total', [data.ev_eur, data.old_eur, data.saved_eur], true));
  $('evSavingsTable').replaceChildren(...rows);
}

function chargeRow(c) {
  const place = PLACES[c.place];
  const kwh = c.kwh == null ? 'energy unknown' : c.kwh.toFixed(1) + ' kWh';
  const day = new Date(c.start_ts * 1000);
  const when = c.place === 'odometer'
    ? day.toLocaleDateString([], { month: 'long', year: 'numeric' }) + ' · ' + Math.round(c.km) + ' km'
    : day.toLocaleDateString([], { day: 'numeric', month: 'short', year: 'numeric' }) + ', ' + fmtClock(c.start_ts);
  const parts = [when, kwh, fmtRate(c.rate_eur_kwh)];
  if (c.solar_kwh > 0) {
    if (c.grid_kwh > 0) parts.push('grid ' + c.grid_kwh.toFixed(1) + ' kWh at ' + fmtRate(c.grid_rate_eur_kwh));
    parts.push('own solar ' + c.solar_kwh.toFixed(1) + ' kWh at the export price, ' + fmtRate(c.export_rate_eur_kwh));
  }
  if (c.estimated) parts.push('estimated');
  const cost = document.createElement('span');
  cost.className = 'ev-charge-cost' + (c.cost_eur == null ? ' muted' : '');
  cost.textContent = (c.estimated && c.cost_eur != null ? '~' : '') + money(c.cost_eur, 2);
  return rowEl({
    glyph: place.glyph, title: place.label, className: 'tesla-session-row', trail: cost,
    // The line wraps (tesla.css), but a figure keeps its unit.
    meta: parts.join(' · ').replace(/(\d) (kWh|km)/g, '$1\u00a0$2'),
  });
}

function renderCharges() {
  const shown = showAll ? data.charges : data.charges.slice(0, FIRST_CHARGES);
  $('evChargeList').replaceChildren(...shown.map(chargeRow));
  if (!shown.length) {
    const none = document.createElement('li');
    none.className = 'action-row tesla-session-none muted small';
    none.textContent = 'No charges yet';
    $('evChargeList').appendChild(none);
  }
  $('evChargesAll').hidden = shown.length === data.charges.length;
  $('evChargesAll').textContent = 'Show all ' + data.charges.length + ' charges';
}

async function render() {
  $('evStatSaved').textContent = money(data.saved_eur, 0);
  $('evStatBreakEven').textContent = breakEvenText(data.break_even);
  $('evStatKm').textContent = Math.round(data.km).toLocaleString('en-GB') + ' km';
  $('evSavingsCaption').textContent = captionText();
  const gaps = gapsText();
  $('evSavingsGaps').textContent = gaps;
  $('evSavingsGaps').hidden = !gaps;
  $('evSavingsBills').textContent = billsText(data.supercharger_import);
  renderTable();
  renderCharges();
  $('evSavingsNote').hidden = true;
  $('evSavingsData').hidden = false;
  setState('ready');
  // The chart is built once the sheet is open: Chart.js sizes to a visible box.
  await loadChartJs();
  if (!chart) chart = createSavingsChart($('evSavingsChart'));
  setSavingsData(chart, data.months.slice(-CHART_MONTHS), data.counted);
}

function openInputs(trigger) {
  openSettingsSheet('evSavingsInputsSheet', trigger);
}

async function loadSavings() {
  const seq = ++loadSeq;
  if (!data) {
    setState('loading');
    showNote(emptyStateEl('euro', 'Working out the savings…'));
  }
  let body;
  try {
    body = await jsonApi('/api/tesla/savings');
  } catch (exc) {
    if (seq !== loadSeq || isAuthRequired(exc)) return;
    data = null;
    setState('error');
    showNote(emptyStateEl('triangle-alert', 'Savings are unavailable right now', {
      actionLabel: 'Retry', onAction: loadSavings,
    }));
    return;
  }
  if (seq !== loadSeq) return;
  if (!body.configured || !body.since) {
    data = null;
    setState('empty');
    showNote(emptyStateEl('euro', body.configured ? 'Enter the purchase date to see the savings' : 'The car is not set up'));
    return;
  }
  data = body;
  await render();
}

// An input changed: the figures on screen are out of date only while the sheet is open.
export function refreshEvSavings() {
  if (savingsSheet.isOpen()) loadSavings();
}

export function restyleEvSavingsChart() {
  restyleSavingsChart(chart);
}

export function wireEvSavings() {
  const opener = $('evSavingsOpen');
  if (!opener) return;
  opener.addEventListener('click', function () {
    showAll = false;
    savingsSheet.open(opener);
    loadSavings();
  });
  $('evSavingsInputsOpen').addEventListener('click', function () { openInputs($('evSavingsInputsOpen')); });
  $('evChargesAll').addEventListener('click', function () {
    showAll = true;
    renderCharges();
  });
}
