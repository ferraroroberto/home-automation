/* What this app needs around the vendored row controls: reading a typed number
 * or day, building a row in code, and wiring the date rows. */

'use strict';

import { bindDateRow } from '../_vendored/controls/row-control/date-row.js';
import { readNumberRow, showNumberRow } from '../_vendored/controls/row-control/number-row.js';

// Number('') is 0, and a decimal comma counts as it does in the number row.
export function toNumber(input) {
  return Number(String(input.value).trim().replace(',', '.'));
}

// A field that may stay empty: null when empty, undefined (with the reason under
// the row) when what was typed is refused.
export function readOptionalNumber(input) {
  if (input.value.trim() !== '') return readNumberRow(input);
  showNumberRow(input, '');
  return null;
}

// The same for a row that saves as it changes: a refused value stays in the
// field, and the last accepted one is what gets sent.
export function keptNumber(input) {
  const typed = readOptionalNumber(input);
  if (typed === undefined) return input.dataset.saved ? Number(input.dataset.saved) : null;
  input.dataset.saved = typed === null ? '' : String(typed);
  return typed;
}

export function isDay(text) {
  return /^\d{4}-\d{2}-\d{2}$/.test(text) && !Number.isNaN(Date.parse(text));
}

export function wireDateRow(row) {
  if (row.dataset.wired) return;
  row.dataset.wired = 'true';
  const text = row.querySelector('.row-control-input');
  const picker = row.querySelector('.row-control-date');
  // The picker opens on the day the row shows, inside the row's own limit.
  row.addEventListener('pointerdown', function () {
    picker.max = text.dataset.max || '';
    picker.value = isDay(text.value) ? text.value : '';
  });
  bindDateRow(row, function () {
    text.dispatchEvent(new Event('input', { bubbles: true }));
    text.dispatchEvent(new Event('change', { bubbles: true }));
  });
}

const SVG = '<svg class="icon';
const CHEVRON = SVG + ' settings-row-chevron" aria-hidden="true"><use href="#i-chevron-down"></use></svg>';

export function rowGroup(...rows) {
  const group = document.createElement('div');
  group.className = 'row-control-group';
  group.dataset.rowSurface = 'edit';
  group.append(...rows);
  return group;
}

// A borderless row around a field built in code. The field gets its class from
// what it is; a picker also gets its chevron, a number its error line.
export function fieldRow(title, control) {
  const row = document.createElement('label');
  row.className = 'settings-row row-control';
  const name = document.createElement('span');
  name.className = 'settings-row-label';
  name.textContent = title;
  row.append(name);
  if (control.tagName === 'SELECT') {
    control.className = 'settings-row-select';
    row.append(control);
    row.insertAdjacentHTML('beforeend', CHEVRON);
  } else if (control.dataset.min !== undefined) {
    control.className = 'settings-row-input';
    const box = document.createElement('span');
    box.className = 'settings-row-number';
    box.append(control);
    const error = document.createElement('span');
    error.className = 'row-control-error';
    error.id = 'rowError' + (fieldRow.errors = (fieldRow.errors || 0) + 1);
    error.setAttribute('role', 'alert');
    error.hidden = true;
    control.setAttribute('aria-describedby', error.id);
    row.append(box, error);
  } else {
    control.className = 'row-control-input';
    row.append(control);
  }
  return row;
}

// A date row built in code around its text input.
export function dateRow(title, input) {
  const row = document.createElement('div');
  row.className = 'settings-row row-control row-control-dated';
  const name = document.createElement('span');
  name.className = 'settings-row-label';
  name.textContent = title;
  input.type = 'text';
  input.className = 'row-control-input';
  input.placeholder = 'No date';
  input.setAttribute('aria-label', title);
  row.append(name, input);
  row.insertAdjacentHTML('beforeend',
    '<button type="button" class="icon-button" data-track="date.pick">' +
    SVG + '" aria-hidden="true"><use href="#i-calendar-days"></use></svg></button>' +
    '<input class="row-control-date" type="date" tabindex="-1" aria-hidden="true">');
  row.querySelector('.icon-button').setAttribute('aria-label', 'Pick a date: ' + title);
  wireDateRow(row);
  return row;
}
