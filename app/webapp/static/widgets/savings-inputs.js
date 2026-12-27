/* The shared savings inputs panel: every figure a savings card rests on.
 *
 * Read from the card's settings endpoint when the sheet opens. Each input is
 * one row, its title with the unit and one value, and saves on change. An empty
 * input means unknown, never zero: clearing one sends null.
 *
 * The card passes its own groups of inputs; the opportunity cost group, its
 * rate choice and the explanation under it are the same on every card and come
 * last. The rows are built here, so an input is one line in one list.
 */

'use strict';

import { toast } from '../shared/state.js';
import { jsonApi, isAuthRequired } from '../shared/api.js';
import { trimNum } from '../shared/format.js';
import { onSettingsSheetOpen, openSettingsSheet } from '../settings/settings.js';

const RATE = { key: 'opportunity_rate_pct', label: 'Own rate', unit: '%/year', step: '0.01' };
const OWN = 'own';

const $ = (id) => document.getElementById(id);

// The title of an input's row: its name and the unit.
function titleOf(field) {
  return field.unit ? field.label + ' (' + field.unit + ')' : field.label;
}

function rowOf(title, control) {
  const row = document.createElement('label');
  row.className = 'row';
  const name = document.createElement('span');
  name.textContent = title;
  row.append(name, control);
  return row;
}

// `panel`: {config, current: the settings last read, tracked: (control) => control}.
function shownValue(panel, field) {
  const stored = panel.current.inputs[field.key];
  if (stored == null) return '';
  return field.type ? stored : trimNum(stored);
}

// "Unknown" is a gap the savings name; an input nothing waits for is only "Not set".
function placeholderFor(panel, field) {
  const own = panel.config.placeholder(field, panel.current);
  if (own != null) return own;
  return field.key === RATE.key || panel.config.optional.has(field.key) ? 'Not set' : 'Unknown';
}

// The number typed; null when empty, undefined when out of range (and says so).
function typedNumber(panel, field, input) {
  if (input.value === '' && !input.validity.badInput) return null;
  const typed = Number(input.value);
  const limit = panel.current.limits[field.key];
  if (input.value !== '' && typed >= limit.min && typed <= limit.max) return typed;
  toast(field.label + ' must be between ' + limit.min + ' and ' + limit.max, 'error');
  return undefined;
}

async function save(panel, name, key, value) {
  try {
    panel.current = await jsonApi(panel.config.endpoint, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ [key]: value }),
    });
    toast('Savings input saved', 'success');
    return true;
  } catch (exc) {
    if (!isAuthRequired(exc)) toast(name + ' was not saved', 'error');
    return false;
  }
}

// A value picked from the field's list; the empty first option is unknown.
function choiceRow(panel, field) {
  // untracked-control-exempt: panel.tracked() below ties the card's own literal id
  const select = document.createElement('select');
  select.className = 'input-native savings-choice';
  select.add(new Option('Unknown', ''));
  field.options.forEach(function ([value, label]) { select.add(new Option(label, value)); });
  select.value = shownValue(panel, field);
  select.dataset.input = field.key;
  panel.tracked(select);
  select.addEventListener('change', async function () {
    if (!(await save(panel, field.label, field.key, select.value || null))) select.value = shownValue(panel, field);
  });
  return rowOf(titleOf(field), select);
}

function inputRow(panel, field) {
  if (field.type === 'choice') return choiceRow(panel, field);
  const input = document.createElement('input');
  input.type = field.type || 'number';
  input.className = 'input-native';
  if (input.type === 'number') {
    const limit = panel.current.limits[field.key];
    input.inputMode = 'decimal';
    input.step = field.step;
    input.min = limit.min;
    input.max = limit.max;
    input.placeholder = placeholderFor(panel, field);
  }
  input.value = shownValue(panel, field);
  input.dataset.input = field.key;
  panel.tracked(input);
  input.addEventListener('change', async function () {
    const value = field.type === 'date' ? input.value || null : typedNumber(panel, field, input);
    if (value === undefined || !(await save(panel, field.label, field.key, value))) {
      input.value = shownValue(panel, field);
    }
  });
  return rowOf(titleOf(field), input);
}

// Which choice the stored rate is: '' is the default, stored as nothing.
function chosenRate(panel) {
  const stored = panel.current.inputs[RATE.key];
  const offer = panel.current.opportunity;
  if (stored == null || stored === offer.default_pct) return '';
  if (stored === 0) return '0';
  return offer.presets.some(function (p) { return p.pct === stored; }) ? String(stored) : OWN;
}

function rateSelect(panel) {
  const offer = panel.current.opportunity;
  // untracked-control-exempt: panel.tracked() below ties the card's own literal id
  const select = document.createElement('select');
  select.className = 'input-native savings-rate';
  select.dataset.input = 'opportunity_choice';
  offer.presets.forEach(function (p) {
    select.add(new Option(p.label + ', ' + trimNum(p.pct) + '%', p.pct === offer.default_pct ? '' : String(p.pct)));
  });
  select.add(new Option('Own rate', OWN));
  select.add(new Option('Off', '0'));
  select.value = chosenRate(panel);
  return panel.tracked(select);
}

// The choice, the own rate's row while it is chosen, and the explanation.
function rateRows(panel) {
  const select = rateSelect(panel);
  let ownRow = select.value === OWN ? inputRow(panel, RATE) : null;
  select.addEventListener('change', async function () {
    if (select.value === OWN) {
      ownRow = inputRow(panel, RATE);
      select.closest('.row').after(ownRow);
      ownRow.lastElementChild.focus();
      return;
    }
    const value = select.value === '' ? null : Number(select.value);
    if (!(await save(panel, 'Return if invested', RATE.key, value))) select.value = chosenRate(panel);
    if (select.value !== OWN && ownRow) {
      ownRow.remove();
      ownRow = null;
    }
  });
  const help = document.createElement('p');
  help.className = 'muted small detail-hint';
  help.textContent = panel.current.opportunity.help;
  return [rowOf('Return if invested', select), ownRow, help].filter(Boolean);
}

function heading(title) {
  const head = document.createElement('h3');
  head.className = 'sheet-section-head';
  head.textContent = title;
  return head;
}

function panelNodes(panel) {
  const own = panel.config.groups.flatMap(function (group) {
    return [heading(group.title), ...group.fields.map(function (field) { return inputRow(panel, field); })];
  });
  return [...own, heading('Opportunity cost'), ...rateRows(panel)];
}

/* config:
 *   prefix       ids are <prefix>SavingsInputs…
 *   endpoint     the card's settings URL (GET and PUT)
 *   groups       [{ title, fields: [{ key, label, unit, step, type, options }] }]; type is
 *                'date', 'choice' (options [[value, label]]) or a number when absent
 *   optional     keys that nothing waits for: empty reads "Not set", not "Unknown"
 *   placeholder  (field, settings) => a card's own placeholder, or null
 *   keyPrefixes  { 'ev_': 'electric car ' }: who a label belongs to when read alone
 *   keyNames     { key: name } for gaps that are not an input here
 *   track        the usage-track name of the rows
 */
export function savingsInputs(config) {
  const fields = config.groups.flatMap(function (group) { return group.fields; });
  const containerId = config.prefix + 'SavingsInputs';
  const panel = {
    config: config,
    current: null,
    tracked: function (control) {
      control.dataset.track = config.track;
      return control;
    },
  };

  // The label an input's name reads as elsewhere, such as in the savings sheet's gaps.
  function label(key) {
    const field = fields.find(function (f) { return f.key === key; });
    if (!field) return (config.keyNames || {})[key] || key;
    const text = field.label.charAt(0).toLowerCase() + field.label.slice(1);
    const owner = Object.keys(config.keyPrefixes || {}).find(function (p) { return key.startsWith(p); });
    return owner ? config.keyPrefixes[owner] + text : text;
  }

  async function load() {
    try {
      panel.current = await jsonApi(config.endpoint);
      $(containerId).replaceChildren(...panelNodes(panel));
    } catch (exc) {
      if (isAuthRequired(exc)) return;
      console.warn('Savings inputs unavailable', exc);
      panel.current = null;
      const note = document.createElement('p');
      note.className = 'muted small';
      note.textContent = 'The inputs could not be read.';
      $(containerId).replaceChildren(note);
    }
  }

  return {
    label: label,
    wire: function () {
      const opener = $(containerId + 'Open');
      if (!opener) return;
      const sheetId = containerId + 'Sheet';
      onSettingsSheetOpen(sheetId, load);
      opener.addEventListener('click', function () { openSettingsSheet(sheetId, opener); });
    },
  };
}
