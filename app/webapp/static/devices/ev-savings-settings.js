/* Settings › Tesla and charger › Savings inputs (#evSavingsInputsSheet).
 *
 * Every figure the savings view uses, from GET/PUT /api/settings/ev-savings,
 * read when Settings or the sheet opens. A single input saves on change; a
 * dated one (a price or yearly cost that changes over time) is a short list of
 * "from this date, this value" records, and saves once a record has both.
 * An empty input means unknown, never zero: clearing one sends null.
 *
 * The rows are built here from FIELDS, so an input is one line in one list.
 */

'use strict';

import { toast } from '../shared/state.js';
import { jsonApi, isAuthRequired } from '../shared/api.js';
import { localIsoDate, trimNum } from '../shared/format.js';
import { onSettingsSheetOpen } from '../settings/settings.js';
import { icon } from '../_vendored/shell/icons/icons.js';

const ENDPOINT = '/api/settings/ev-savings';

const YEARLY = { unit: '€/year', step: '1' };
const GROUPS = [
  { title: 'Purchase', fields: [
    { key: 'purchase_date', label: 'Purchase date', type: 'date' },
    { key: 'purchase_odometer_km', label: 'Odometer that day', unit: 'km', step: '1' },
  ] },
  { title: 'Electric car', fields: [
    { key: 'ev_price_eur', label: 'Purchase price', unit: '€', step: '1' },
    { key: 'ev_kwh_per_100km', label: 'Efficiency', unit: 'kWh/100 km', step: '0.1' },
    { key: 'ev_insurance_eur_year', label: 'Insurance', dated: true, ...YEARLY },
    { key: 'ev_maintenance_eur_year', label: 'Maintenance', dated: true, ...YEARLY },
    { key: 'ev_road_tax_eur_year', label: 'Road tax', dated: true, ...YEARLY },
  ] },
  { title: 'Previous car', fields: [
    { key: 'old_price_eur', label: 'Purchase price', unit: '€', step: '1',
      hint: 'For the record. Already spent, so it is in no total.' },
    { key: 'old_value_eur', label: 'Value at the switch', unit: '€', step: '1' },
    { key: 'old_repair_eur', label: 'Repair needed to keep it', unit: '€', step: '1' },
    { key: 'old_l_per_100km', label: 'Fuel consumption', unit: 'L/100 km', step: '0.1' },
    { key: 'old_fuel_eur_l', label: 'Fuel price', dated: true, unit: '€/L', step: '0.001' },
    { key: 'old_insurance_eur_year', label: 'Insurance', dated: true, ...YEARLY },
    { key: 'old_maintenance_eur_year', label: 'Maintenance', dated: true, ...YEARLY },
    { key: 'old_road_tax_eur_year', label: 'Road tax', dated: true, ...YEARLY },
  ] },
  { title: 'Charging away and estimates', fields: [
    { key: 'supercharger_eur_kwh', label: 'Supercharger price', dated: true, unit: '€/kWh', step: '0.001' },
    { key: 'other_eur_kwh', label: 'Other chargers', dated: true, unit: '€/kWh', step: '0.001' },
    { key: 'estimated_eur_kwh', label: 'Price of estimated charges', unit: '€/kWh', step: '0.001',
      hint: 'Empty uses the average price of a home charge.' },
  ] },
];
const FIELDS = GROUPS.flatMap(function (group) { return group.fields; });
// These have a default when empty, or are in no total: empty is not a gap.
const OPTIONAL = new Set(['ev_kwh_per_100km', 'old_price_eur', 'estimated_eur_kwh', 'supercharger_eur_kwh', 'other_eur_kwh']);

const $ = (id) => document.getElementById(id);

let current = null;
let onChanged = function () {};

// The label an input's name reads as elsewhere, such as in the savings sheet's gaps.
export function savingsInputLabel(key) {
  const field = FIELDS.find(function (f) { return f.key === key; });
  if (!field) return key === 'tariff' ? 'electricity tariff' : key;
  const label = field.label.charAt(0).toLowerCase() + field.label.slice(1);
  if (key.startsWith('ev_')) return 'electric car ' + label;
  if (key.startsWith('old_')) return 'previous car ' + label;
  return label;
}

function isUnknown(field) {
  const value = current.inputs[field.key];
  return field.dated ? !value.length : value == null;
}

function renderRowValue() {
  const value = $('evSavingsInputsValue');
  if (!current) {
    value.textContent = 'Unknown';
    value.dataset.tone = 'attention';
    return;
  }
  const unknown = FIELDS.filter(function (f) { return !OPTIONAL.has(f.key) && isUnknown(f); }).length;
  value.textContent = unknown ? unknown + ' unknown' : 'All set';
  delete value.dataset.tone;
}

function inputEl(field, type, value, label) {
  const input = document.createElement('input');
  input.type = type;
  input.className = 'input-native';
  input.setAttribute('aria-label', label);
  if (type === 'number') {
    const limit = current.limits[field.key];
    input.inputMode = 'decimal';
    input.step = field.step;
    input.min = limit.min;
    input.max = limit.max;
    input.placeholder = placeholderFor(field);
  }
  input.value = value == null ? '' : type === 'number' ? trimNum(value) : value;
  return input;
}

// "Unknown" is a gap the row in Settings counts; an input nothing waits for is only "Not set".
function emptyWord(field) {
  return OPTIONAL.has(field.key) ? 'Not set' : 'Unknown';
}

function placeholderFor(field) {
  const measured = current.measured_kwh_per_100km;
  if (field.key === 'ev_kwh_per_100km' && measured != null) return trimNum(measured) + ' measured';
  return field.key === 'estimated_eur_kwh' ? 'Average' : emptyWord(field);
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
    renderRowValue();
    toast('Savings input saved', 'success');
    onChanged();
    return true;
  } catch (exc) {
    if (!isAuthRequired(exc)) toast(field.label + ' was not saved', 'error');
    return false;
  }
}

function labelEl(field) {
  const text = document.createElement('span');
  text.className = 'ev-input-label';
  text.textContent = field.label;
  if (field.unit) {
    const unit = document.createElement('span');
    unit.className = 'muted small';
    unit.textContent = field.unit;
    text.appendChild(unit);
  }
  if (field.hint) {
    const hint = document.createElement('span');
    hint.className = 'muted small';
    hint.textContent = field.hint;
    text.appendChild(hint);
  }
  return text;
}

function singleRow(field) {
  const row = document.createElement('div');
  row.className = 'row';
  const input = inputEl(field, field.type || 'number', current.inputs[field.key], field.label);
  input.dataset.input = field.key;
  input.dataset.track = 'settings.ev-savings-input';
  input.addEventListener('change', async function () {
    const value = field.type === 'date' ? input.value || null : typedNumber(field, input);
    if (value === undefined || !(await save(field, value))) {
      const stored = current.inputs[field.key];
      input.value = stored == null ? '' : field.type === 'date' ? stored : trimNum(stored);
    }
  });
  row.append(labelEl(field), input);
  return row;
}

// One dated record: its date, its value, and a button that removes it.
function recordEl(field, record, onEdit, onRemove) {
  const li = document.createElement('li');
  li.className = 'ev-record';
  const day = inputEl(field, 'date', record.from, field.label + ' from');
  const value = inputEl(field, 'number', record.value, field.label + ' value');
  day.dataset.track = 'settings.ev-savings-record-date';
  value.dataset.track = 'settings.ev-savings-record-value';
  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'icon-button';
  remove.dataset.track = 'settings.ev-savings-record-remove';
  remove.setAttribute('aria-label', 'Remove this ' + field.label.toLowerCase() + ' record');
  remove.innerHTML = icon('trash-2');
  day.addEventListener('change', function () { record.from = day.value; onEdit(); });
  value.addEventListener('change', function () {
    const typed = typedNumber(field, value);
    if (typed === undefined) {
      value.value = record.value == null ? '' : trimNum(record.value);
      return;
    }
    record.value = typed;
    onEdit();
  });
  remove.addEventListener('click', onRemove);
  li.append(day, value, remove);
  return li;
}

function datedBlock(field) {
  const block = document.createElement('div');
  block.className = 'ev-dated';
  block.dataset.input = field.key;
  const head = document.createElement('div');
  head.className = 'ev-dated-head';
  const add = document.createElement('button');
  add.type = 'button';
  add.className = 'button-tint';
  add.dataset.track = 'settings.ev-savings-record-add';
  add.textContent = 'Add';
  add.setAttribute('aria-label', 'Add a ' + field.label.toLowerCase() + ' record');
  head.append(labelEl(field), add);
  const list = document.createElement('ul');
  list.className = 'ev-records';
  block.append(head, list);

  let records = current.inputs[field.key].map(function (r) { return { ...r }; });

  async function store() {
    // A record still missing its date or value waits on the page.
    const complete = records.filter(function (r) { return r.from && r.value != null; });
    if (JSON.stringify(complete) === JSON.stringify(current.inputs[field.key])) return;
    if (!(await save(field, complete))) {
      records = current.inputs[field.key].map(function (r) { return { ...r }; });
      render();
    }
  }

  function render() {
    list.replaceChildren(...records.map(function (record) {
      return recordEl(field, record, store, function () {
        records = records.filter(function (r) { return r !== record; });
        render();
        store();
        add.focus();
      });
    }));
    if (records.length) return;
    const none = document.createElement('li');
    none.className = 'muted small';
    none.textContent = emptyWord(field);
    list.appendChild(none);
  }

  add.addEventListener('click', function () {
    records.push({ from: records.length ? localIsoDate() : current.inputs.purchase_date || localIsoDate(), value: null });
    render();
    list.lastElementChild.querySelector('input[type=number]').focus();
  });
  render();
  return block;
}

function render() {
  renderRowValue();
  $('evSavingsInputs').replaceChildren(...GROUPS.flatMap(function (group) {
    const head = document.createElement('h3');
    head.className = 'sheet-section-head';
    head.textContent = group.title;
    return [head, ...group.fields.map(function (f) { return f.dated ? datedBlock(f) : singleRow(f); })];
  }));
}

export async function loadEvSavingsSettings() {
  try {
    current = await jsonApi(ENDPOINT);
    render();
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    console.warn('EV savings inputs unavailable', exc);
    current = null;
    renderRowValue();
    const note = document.createElement('p');
    note.className = 'muted small';
    note.textContent = 'The inputs could not be read.';
    $('evSavingsInputs').replaceChildren(note);
  }
}

export function onEvSavingsSettingsTab(tab) {
  if (tab === 'settings') loadEvSavingsSettings();
}

// `changed` runs after each save, so an open savings view re-reads its figures.
export function wireEvSavingsSettings(changed) {
  onChanged = changed;
  onSettingsSheetOpen('evSavingsInputsSheet', loadEvSavingsSettings);
}
