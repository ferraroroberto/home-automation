/* The car's Savings sheet (#evSavingsSheet), opened from the Car card.
 *
 * The shared savings card (widgets/savings-view.js) over GET /api/tesla/savings,
 * with what is the car's own: the distance, where the Supercharger bills stand,
 * and every charge with its place, energy, rate and cost.
 *
 * A charge worked out from the odometer, or priced without a meter reading,
 * says "estimated". One still waiting for a price says "No price", and stays
 * listed while the list is short.
 */

'use strict';

import { fmtClock } from '../shared/format.js';
import { chipEl } from '../widgets/chip.js';
import { rowEl } from '../widgets/row.js';
import { fmtMoney, savingsView } from '../widgets/savings-view.js';
import { savingsInputLabel, savingsInputOpener } from './ev-savings-settings.js';

const FIRST_CHARGES = 10;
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

let data = null;
let showAll = false;

function money(value, digits) {
  return fmtMoney(value, data.currency, digits);
}

function fmtRate(value) {
  return value == null ? 'rate unknown' : money(value, 3) + '/kWh';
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
  let cost = document.createElement('span');
  cost.className = 'ev-charge-cost' + (c.cost_eur == null ? ' muted' : '');
  cost.textContent = (c.estimated && c.cost_eur != null ? '~' : '') + money(c.cost_eur, 2);
  if (c.needs) cost = chipEl('No price', 'attention', 'ev-charge-cost');
  return rowEl({
    glyph: place.glyph, title: place.label, className: 'tesla-session-row', trail: cost,
    // The line wraps (tesla.css), but a figure keeps its unit.
    meta: parts.join(' · ').replace(/(\d) (kWh|km)/g, '$1\u00a0$2'),
  });
}

function renderCharges() {
  const shown = data.charges.filter(function (c, i) { return showAll || i < FIRST_CHARGES || c.needs; });
  document.getElementById('evChargeList').replaceChildren(...shown.map(chargeRow));
  if (!shown.length) {
    const none = document.createElement('li');
    none.className = 'action-row tesla-session-none muted small';
    none.textContent = 'No charges yet';
    document.getElementById('evChargeList').appendChild(none);
  }
  document.getElementById('evChargesAll').hidden = shown.length === data.charges.length;
  document.getElementById('evChargesAll').textContent = 'Show all ' + data.charges.length + ' charges';
}

const view = savingsView({
  prefix: 'ev',
  endpoint: '/api/tesla/savings',
  sides: { after: 'Electric', before: 'Previous' },
  categories: { energy: 'Energy', insurance: 'Insurance', maintenance: 'Maintenance', road_tax: 'Road tax' },
  bothSides: 'both cars',
  stats: [{ id: 'Km', label: 'Distance', text: function (d) { return Math.round(d.km).toLocaleString('en-GB') + ' km'; } }],
  notes: [{
    id: 'SavingsBills', testId: 'ev-savings-bills',
    text: function (d) { return billsText(d.supercharger_import); },
  }],
  gapLabel: function (key) { return GAP_LABELS[key] || savingsInputLabel(key); },
  gapOpen: savingsInputOpener,
  gapTrack: 'devices.ev-savings-gap',
  extraGaps: function (d) {
    return d.unpriced_charges ? ['Charges with no energy reading, not counted: ' + d.unpriced_charges + '.'] : [];
  },
  chartLabel: 'Cost per month of the electric and the previous car, energy and fixed costs',
  loadingText: 'Working out the savings…',
  emptyText: function (body) {
    if (!body.configured) return 'The car is not set up';
    return body.since ? null : 'Enter the purchase date in Savings inputs';
  },
  onOpen: function () { showAll = false; },
  renderDetails: function (body) {
    data = body;
    renderCharges();
  },
});

export function restyleEvSavingsChart() {
  view.restyle();
}

export function wireEvSavings() {
  view.wire();
  const all = document.getElementById('evChargesAll');
  if (!all) return;
  all.addEventListener('click', function () {
    showAll = true;
    renderCharges();
  });
}
