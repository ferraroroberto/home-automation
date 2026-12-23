/* The unit lookup and form-field helpers the unit sheet (units.js) and its
 * schedule editor (ac-schedules.js) share.
 */

'use strict';

import { state } from '../shared/state.js';
import { optionLabel } from './unit-format.js';

export function unitById(id) {
  return state.units.find(function (u) { return u.unit_id === id; });
}

export function fillSelect(sel, options, current) {
  sel.innerHTML = '';
  options.forEach(function (o) {
    const opt = document.createElement('option');
    opt.value = o;
    opt.textContent = optionLabel(o);
    if (o === current) opt.selected = true;
    sel.appendChild(opt);
  });
}

// A number input → a float, or null when blank/invalid (clears the target).
export function numOrNull(input) {
  const raw = (input.value || '').trim();
  if (raw === '') return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}
