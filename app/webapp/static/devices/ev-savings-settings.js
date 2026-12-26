/* The Savings inputs sheet (#evSavingsInputsSheet), opened from the Car card.
 *
 * Every figure the savings view uses, from GET/PUT /api/settings/ev-savings,
 * read when the sheet opens. Each input is one row, its title with the unit
 * and one value, and saves on change. An empty input means unknown, never
 * zero: clearing one sends null.
 *
 * The rows are built here from GROUPS, so an input is one line in one list.
 */

'use strict';

import { toast } from '../shared/state.js';
import { jsonApi, isAuthRequired } from '../shared/api.js';
import { trimNum } from '../shared/format.js';
import { onSettingsSheetOpen, openSettingsSheet } from '../settings/settings.js';

const ENDPOINT = '/api/settings/ev-savings';

const YEARLY = { unit: 'EUR/year', step: '1' };
const GROUPS = [
  { title: 'Purchase', fields: [
    { key: 'purchase_date', label: 'Purchase date', type: 'date' },
    { key: 'purchase_odometer_km', label: 'Odometer that day', unit: 'km', step: '1' },
  ] },
  { title: 'Electric car', fields: [
    { key: 'ev_price_eur', label: 'Purchase price', unit: 'EUR', step: '1' },
    { key: 'incentives_eur', label: 'Tax incentives', unit: 'EUR', step: '1' },
    { key: 'charger_eur', label: 'Home charger', unit: 'EUR', step: '1' },
    { key: 'ev_kwh_per_100km', label: 'Efficiency', unit: 'kWh/100 km', step: '0.1' },
    { key: 'ev_insurance_eur_year', label: 'Insurance', ...YEARLY },
    { key: 'ev_maintenance_eur_year', label: 'Maintenance', ...YEARLY },
    { key: 'ev_road_tax_eur_year', label: 'Road tax', ...YEARLY },
  ] },
  { title: 'Previous car', fields: [
    { key: 'old_price_eur', label: 'Purchase price', unit: 'EUR', step: '1' },
    { key: 'old_value_eur', label: 'Sale price', unit: 'EUR', step: '1' },
    { key: 'old_repair_eur', label: 'Repair needed to keep it', unit: 'EUR', step: '1' },
    { key: 'old_l_per_100km', label: 'Fuel consumption', unit: 'L/100 km', step: '0.1' },
    { key: 'old_fuel_eur_l', label: 'Fuel price', unit: 'EUR/L', step: '0.001' },
    { key: 'old_insurance_eur_year', label: 'Insurance', ...YEARLY },
    { key: 'old_maintenance_eur_year', label: 'Maintenance', ...YEARLY },
    { key: 'old_road_tax_eur_year', label: 'Road tax', ...YEARLY },
  ] },
  { title: 'Charging away and estimates', fields: [
    { key: 'other_eur_kwh', label: 'Other chargers', unit: 'EUR/kWh', step: '0.001' },
    { key: 'estimated_eur_kwh', label: 'Price of estimated charges', unit: 'EUR/kWh', step: '0.001' },
    { key: 'before_recording_eur_kwh', label: 'Charging before recording', unit: 'EUR/kWh', step: '0.001' },
  ] },
];
const FIELDS = GROUPS.flatMap(function (group) { return group.fields; });
// These have a default when empty, or are in no total: empty is not a gap.
const OPTIONAL = new Set([
  'ev_kwh_per_100km', 'old_price_eur', 'estimated_eur_kwh', 'other_eur_kwh', 'before_recording_eur_kwh',
]);

const $ = (id) => document.getElementById(id);

let current = null;

// The label an input's name reads as elsewhere, such as in the savings sheet's gaps.
export function savingsInputLabel(key) {
  const field = FIELDS.find(function (f) { return f.key === key; });
  if (!field) return key === 'tariff' ? 'electricity tariff' : key;
  const label = field.label.charAt(0).toLowerCase() + field.label.slice(1);
  if (key.startsWith('ev_')) return 'electric car ' + label;
  if (key.startsWith('old_')) return 'previous car ' + label;
  return label;
}

// The title of an input's row: its name and the unit.
function titleOf(field) {
  return field.unit ? field.label + ' (' + field.unit + ')' : field.label;
}

function inputEl(field) {
  const input = document.createElement('input');
  input.type = field.type || 'number';
  input.className = 'input-native';
  if (input.type === 'number') {
    const limit = current.limits[field.key];
    input.inputMode = 'decimal';
    input.step = field.step;
    input.min = limit.min;
    input.max = limit.max;
    input.placeholder = placeholderFor(field);
  }
  input.value = shownValue(field);
  return input;
}

function shownValue(field) {
  const stored = current.inputs[field.key];
  if (stored == null) return '';
  return field.type === 'date' ? stored : trimNum(stored);
}

// "Unknown" is a gap the savings name; an input nothing waits for is only "Not set".
function placeholderFor(field) {
  const measured = current.measured_kwh_per_100km;
  if (field.key === 'ev_kwh_per_100km' && measured != null) return '~' + trimNum(measured);
  if (field.key === 'estimated_eur_kwh') return 'Average';
  return OPTIONAL.has(field.key) ? 'Not set' : 'Unknown';
}

// The number typed; null when empty, undefined when out of range (and says so).
function typedNumber(field, input) {
  if (input.value === '' && !input.validity.badInput) return null;
  const typed = Number(input.value);
  const limit = current.limits[field.key];
  if (input.value !== '' && typed >= limit.min && typed <= limit.max) return typed;
  toast(field.label + ' must be between ' + limit.min + ' and ' + limit.max, 'error');
  return undefined;
}

async function save(field, value) {
  try {
    current = await jsonApi(ENDPOINT, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ [field.key]: value }),
    });
    toast('Savings input saved', 'success');
    return true;
  } catch (exc) {
    if (!isAuthRequired(exc)) toast(field.label + ' was not saved', 'error');
    return false;
  }
}

function inputRow(field) {
  const row = document.createElement('label');
  row.className = 'row';
  const title = document.createElement('span');
  title.textContent = titleOf(field);
  const input = inputEl(field);
  input.dataset.input = field.key;
  input.dataset.track = 'devices.ev-savings-input';
  input.addEventListener('change', async function () {
    const value = field.type === 'date' ? input.value || null : typedNumber(field, input);
    if (value === undefined || !(await save(field, value))) input.value = shownValue(field);
  });
  row.append(title, input);
  return row;
}

function render() {
  $('evSavingsInputs').replaceChildren(...GROUPS.flatMap(function (group) {
    const head = document.createElement('h3');
    head.className = 'sheet-section-head';
    head.textContent = group.title;
    return [head, ...group.fields.map(inputRow)];
  }));
}

async function loadInputs() {
  try {
    current = await jsonApi(ENDPOINT);
    render();
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    console.warn('EV savings inputs unavailable', exc);
    current = null;
    const note = document.createElement('p');
    note.className = 'muted small';
    note.textContent = 'The inputs could not be read.';
    $('evSavingsInputs').replaceChildren(note);
  }
}

export function wireEvSavingsSettings() {
  const opener = $('evSavingsInputsOpen');
  if (!opener) return;
  onSettingsSheetOpen('evSavingsInputsSheet', loadInputs);
  opener.addEventListener('click', function () { openSettingsSheet('evSavingsInputsSheet', opener); });
}
