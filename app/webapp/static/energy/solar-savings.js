/* The Solar savings sheet (#solarSavingsSheet), opened from Energy › History › Money.
 *
 * The shared savings card (widgets/savings-view.js) over
 * GET /api/energy/solar-savings, with what is solar's own: the two cases of the
 * tax breaks, confirmed or expected, and the hours with no monitoring.
 */

'use strict';

import { savingsView } from '../widgets/savings-view.js';
import { savingsInputLabel } from './solar-savings-settings.js';

// What the totals miss that is not an input of the sheet.
const GAP_LABELS = {
  installed_on: 'the start date in the solar configuration',
  tariff: 'the electricity tariff',
  energy_history: 'a month of energy readings',
};
const BREAK_LABELS = {
  income_tax: 'the income-tax deduction',
  property_tax: 'the property-tax bonus',
  works_tax_refund: 'the works-tax refund',
};

let expected = false;

function extraGaps(d) {
  const out = [];
  if (d.pending.length) {
    out.push('Requested, not confirmed and not counted: ' +
      d.pending.map(function (key) { return BREAK_LABELS[key]; }).join(', ') + '.');
  }
  if (d.missing_hours) out.push('Hours with no monitoring, not counted: ' + d.missing_hours + '.');
  if (d.panels == null) out.push('Panel count: not set in the solar configuration.');
  return out;
}

const view = savingsView({
  prefix: 'solar',
  endpoint: function () { return '/api/energy/solar-savings?expected=' + expected; },
  sides: { after: 'With solar', before: 'Without' },
  categories: { electricity: 'Electricity', heating: 'Heating' },
  restLabel: 'heating',
  upFrontLabel: 'paid up front',
  captionLead: function (d) {
    const lead = d.expected ? ['Expected, not confirmed'] : [];
    return d.panels == null ? lead : [...lead, d.panels + ' panels'];
  },
  bothSides: 'both sides',
  stats: [{
    id: 'Breaks', label: 'Tax breaks counted',
    text: function (d) { return new Intl.NumberFormat('en-GB', { style: 'currency', currency: d.currency, maximumFractionDigits: 0 }).format(d.tax_breaks_eur); },
  }],
  notes: [],
  gapLabel: function (key) { return GAP_LABELS[key] || savingsInputLabel(key); },
  extraGaps: extraGaps,
  chartLabel: 'Cost per month with and without solar, electricity and heating',
  loadingText: 'Working out the savings…',
  emptyText: function (body) {
    return body.since ? null : 'Set the start date (installed_on) in the solar configuration';
  },
  onOpen: function () { showCase(false); },
  renderDetails: function () {},
});

function showCase(value) {
  expected = value;
  document.querySelectorAll('#solarSavingsCase [data-expected]').forEach(function (button) {
    button.setAttribute('aria-pressed', String(button.dataset.expected === String(value)));
  });
}

export function restyleSolarSavingsChart() {
  view.restyle();
}

export function wireSolarSavings() {
  view.wire();
  const control = document.getElementById('solarSavingsCase');
  if (!control) return;
  control.addEventListener('click', function (event) {
    const button = event.target.closest('[data-expected]');
    if (!button || button.getAttribute('aria-pressed') === 'true') return;
    showCase(button.dataset.expected === 'true');
    view.reload();
  });
}
