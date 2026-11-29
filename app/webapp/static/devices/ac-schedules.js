/* The AC unit sheet's schedules: the rows on its Schedules page and the staged
 * add/edit dialog (dense-editor.js). This module holds the open unit's entry
 * list; units.js owns the sheet around it and says when to reset and read it.
 */

'use strict';

import { state, els } from '../state.js';
import { jsonApi, isAuthRequired } from '../api.js';
import { buildToggle, setToggleState, isToggleOn, wireToggle } from '../toggle.js';
import { rowEl } from '../row.js';
import { denseListEditor } from '../dense-editor.js';
import { ALL_DAYS, daysSummary, renderDayPicker } from '../days.js';
import { fmtTempShort, optionLabel, modeLabel, scheduleCount } from './unit-format.js';
import { unitById, fillSelect, numOrNull } from './unit-fields.js';

// Not loaded until the unit's list is read, so a summary never claims a value
// it hasn't read.
let currentScheduleEntries = [];
let schedulesLoaded = false;

// Unknown until the list has been read (blank, never a guessed "None").
export function scheduleSummary(unit) {
  if (!schedulesLoaded) {
    const count = scheduleCount(unit);
    return count ? count + ' on' : '';
  }
  const total = currentScheduleEntries.length;
  if (!total) return 'None';
  const on = currentScheduleEntries.filter(function (e) { return e.enabled !== false; }).length;
  return on === total ? on + ' on' : on + ' of ' + total + ' on';
}

// Forget the open unit's list. Add and save stay off until the next read lands:
// each save PUTs the whole list, so one built on an unread list would erase it.
export function resetAcSchedules() {
  currentScheduleEntries = [];
  schedulesLoaded = false;
  scheduleEditor.setLoaded(false);
}

// A failed read leaves the list unloaded (api.js raises the sign-in sheet).
export async function loadAcSchedules(unitId) {
  try {
    const body = await jsonApi('/api/units/' + encodeURIComponent(unitId) + '/schedule');
    if (state.selectedId !== unitId) return;
    currentScheduleEntries = normalizeScheduleEntries(body);
    schedulesLoaded = true;
    scheduleEditor.setLoaded(true);
    renderAcSchedules();
  } catch (exc) {
    if (isAuthRequired(exc) || state.selectedId !== unitId) return;
    scheduleEditor.setLoaded(false);
  }
}

function newScheduleId() {
  if (window.crypto && typeof window.crypto.randomUUID === 'function') {
    return 'sched-' + window.crypto.randomUUID().slice(0, 8);
  }
  return 'sched-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 6);
}

function normalizeScheduleEntries(body) {
  let raw = [];
  if (Array.isArray(body)) raw = body;
  else if (body && Array.isArray(body.entries)) raw = body.entries;
  return raw.map(function (entry, idx) {
    const merged = Object.assign({ id: 'schedule-' + (idx + 1), enabled: true, time: '08:00', power: true }, entry);
    // No days means every day, as the server reads it.
    if (!Array.isArray(merged.days) || !merged.days.length) merged.days = ALL_DAYS.slice();
    return merged;
  });
}

function scheduleDefaults() {
  const unit = unitById(state.selectedId) || {};
  return {
    id: newScheduleId(),
    enabled: true,
    time: '08:00',
    days: ALL_DAYS.slice(),
    power: true,
    operation_mode: unit.operation_mode || null,
    set_temperature: unit.set_temperature == null ? null : unit.set_temperature,
    target_temperature: null,
    fan_speed: unit.fan_speed || null,
    vane_vertical_direction: unit.has_vane_vertical ? (unit.vane_vertical || null) : null,
    vane_horizontal_direction: unit.has_vane_horizontal ? (unit.vane_horizontal || null) : null,
  };
}

// "On · Weekdays · cool 25° · fan 2" — what the entry will do, and when.
function scheduleMeta(entry) {
  const days = daysSummary(entry.days);
  if (entry.power === false) return 'Off · ' + days;
  const parts = ['On', days];
  if (entry.operation_mode) {
    parts.push(modeLabel(entry.operation_mode).toLowerCase() +
      (entry.set_temperature == null ? '' : ' ' + fmtTempShort(entry.set_temperature)));
  } else if (entry.set_temperature != null) {
    parts.push(fmtTempShort(entry.set_temperature));
  }
  if (entry.target_temperature != null) parts.push('room ' + fmtTempShort(entry.target_temperature));
  if (entry.fan_speed) parts.push('fan ' + optionLabel(entry.fan_speed).toLowerCase());
  return parts.join(' · ');
}

export function renderAcSchedules() {
  els.schedList.innerHTML = '';
  els.schedNote.hidden = !schedulesLoaded || currentScheduleEntries.length > 0;
  currentScheduleEntries
    .map(function (entry, idx) { return { entry: entry, idx: idx }; })
    .sort(function (a, b) { return (a.entry.time || '').localeCompare(b.entry.time || ''); })
    .forEach(function (item) {
      const entry = item.entry;
      const toggle = buildToggle('ac-schedule-enabled', entry.enabled !== false, function (on) {
        scheduleEditor.save(currentScheduleEntries.map(function (e, index) {
          return index === item.idx ? Object.assign({}, e, { enabled: on }) : e;
        }));
      }, 'ac.schedule-row-enabled');
      toggle.setAttribute('aria-label', 'Enable schedule at ' + entry.time);
      const row = rowEl({
        title: entry.time || '08:00',
        meta: scheduleMeta(entry),
        openLabel: 'Edit schedule at ' + entry.time,
        onOpen: function (main) { scheduleEditor.open(item.idx, main); },
        trail: toggle,
      });
      row.dataset.acScheduleId = entry.id;
      els.schedList.appendChild(row);
    });
  const unit = state.selectedId ? unitById(state.selectedId) : null;
  if (unit) els.detailSchedValue.textContent = scheduleSummary(unit);
}

function syncScheduleProfile() {
  els.acScheduleProfile.hidden = els.acSchedulePower.value === 'false';
}

function renderEditorDays() {
  const staged = scheduleEditor.staged;
  if (!staged) return;
  renderDayPicker(els.acScheduleDays, staged.days, function (days) {
    staged.days = days;
    renderEditorDays();
  });
}

const scheduleEditor = denseListEditor({
  requireLoad: true,
  dialog: els.acScheduleDialog,
  addButton: els.schedAdd,
  closeButton: els.acScheduleEditorClose,
  saveButton: els.acScheduleSave,
  deleteButton: els.acScheduleDelete,
  titleEl: els.acScheduleEditorTitle,
  listEl: els.schedList,
  focusEl: els.acScheduleTime,
  rowIdAttr: 'data-ac-schedule-id',
  titles: { add: 'Add schedule', edit: 'Edit schedule' },
  deleteConfirm: {
    title: 'Delete this schedule?',
    message: 'This schedule will be removed permanently.',
  },
  toasts: { saved: 'Schedules saved', failed: "Couldn't save schedules" },
  defaults: scheduleDefaults,
  getEntries: function () { return currentScheduleEntries; },
  setEntries: function (entries) { currentScheduleEntries = entries; },
  normalize: normalizeScheduleEntries,
  render: renderAcSchedules,
  populate: function (staged) {
    const unit = unitById(state.selectedId) || {};
    setToggleState(els.acScheduleEnabled, staged.enabled !== false);
    els.acScheduleTime.value = staged.time || '08:00';
    els.acSchedulePower.value = staged.power === false ? 'false' : 'true';
    renderEditorDays();
    fillSelect(els.acScheduleMode, unit.operation_modes || [], staged.operation_mode || unit.operation_mode);
    Array.from(els.acScheduleMode.options).forEach(function (opt) { opt.textContent = modeLabel(opt.value); });
    els.acScheduleTemp.value = staged.set_temperature == null ? '' : staged.set_temperature;
    els.acScheduleTarget.value = staged.target_temperature == null ? '' : staged.target_temperature;
    fillSelect(els.acScheduleFan, unit.fan_speeds || [], staged.fan_speed || unit.fan_speed);
    els.acScheduleVvRow.hidden = !unit.has_vane_vertical;
    if (unit.has_vane_vertical) {
      fillSelect(els.acScheduleVv, unit.vane_vertical_options || [], staged.vane_vertical_direction || unit.vane_vertical);
    }
    els.acScheduleVhRow.hidden = !unit.has_vane_horizontal;
    if (unit.has_vane_horizontal) {
      fillSelect(els.acScheduleVh, unit.vane_horizontal_options || [], staged.vane_horizontal_direction || unit.vane_horizontal);
    }
    syncScheduleProfile();
  },
  collect: function (staged) {
    staged.enabled = isToggleOn(els.acScheduleEnabled);
    staged.time = els.acScheduleTime.value || '08:00';
    staged.power = els.acSchedulePower.value !== 'false';
    staged.operation_mode = els.acScheduleMode.value || null;
    staged.set_temperature = numOrNull(els.acScheduleTemp);
    staged.target_temperature = numOrNull(els.acScheduleTarget);
    staged.fan_speed = els.acScheduleFan.value || null;
    staged.vane_vertical_direction = els.acScheduleVvRow.hidden ? null : (els.acScheduleVv.value || null);
    staged.vane_horizontal_direction = els.acScheduleVhRow.hidden ? null : (els.acScheduleVh.value || null);
  },
  get endpoint() {
    return '/api/units/' + encodeURIComponent(state.selectedId) + '/schedule';
  },
  bodyKey: 'entries',
  // The unit payload carries a summary (how many are on); keep it in step so
  // a later open shows the right count before its list is read.
  afterSave: function (entries) {
    const id = state.selectedId;
    const on = entries.filter(function (e) { return e.enabled !== false; }).length;
    state.units = state.units.map(function (u) {
      if (u.unit_id !== id) return u;
      return Object.assign({}, u, { schedule: Object.assign({}, u.schedule, { enabled: on > 0, count: on }) });
    });
  },
});

export function wireAcSchedules() {
  wireToggle(els.acScheduleEnabled, function (on) {
    if (scheduleEditor.staged) scheduleEditor.staged.enabled = on;
  });
  els.acSchedulePower.addEventListener('change', syncScheduleProfile);
  scheduleEditor.wire();
}
