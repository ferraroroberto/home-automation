/* Alarm-schedule editor (split out of security.js).
 *
 * Owns the schedule CRUD: load/normalise/render the schedule rows
 * (in the Automations › Schedules sheet, plus the glance card's
 * "Next:" line) and persist edits through GET/PUT /api/security/schedules. The action set
 * (ACTIONS / ACTION_LABELS) is owned by the alarm module and imported here so
 * the schedule's action dropdown stays in lockstep with the alarm pills. The
 * fields every schedule has are schedule-editor.js's.
 */

'use strict';

import { state, els } from '../shared/state.js';
import { jsonApi, isAuthRequired } from '../shared/api.js';
import { ACTIONS, ACTION_LABELS } from './security-alarm.js';
import { buildToggle } from '../widgets/toggle.js';
import { denseListEditor } from '../widgets/dense-editor.js';
import { rowEl } from '../widgets/row.js';
import { friendlyError } from '../shared/format.js';
import { DAYS } from '../shared/days.js';
import {
  dateWords, lateOneOffNotice, nextRun, rowSummary, rowTail, scheduleEntry, scheduleFields,
} from '../widgets/schedule-editor.js';

function scheduleDefaults() {
  return {
    id: 'schedule-' + Date.now().toString(36),
    enabled: true,
    time: '21:00',
    days: ['mon', 'tue', 'wed', 'thu', 'fri'],
    date: null,
    action: 'arm',
  };
}

function normalizedSchedules(entries) {
  return (entries || state.securitySchedules || []).map(function (entry, idx) {
    return {
      ...scheduleEntry(entry, 'schedule-' + (idx + 1), '21:00'),
      action: ACTIONS.includes(entry.action) ? entry.action : 'arm',
    };
  });
}

// The Automations row's value: how many are on, else "None".
function renderScheduleCount() {
  if (!els.securitySchedulesCount) return;
  const enabled = (state.securitySchedules || []).filter(function (entry) { return entry.enabled !== false; }).length;
  els.securitySchedulesCount.textContent = enabled > 0 ? enabled + ' active' : 'None';
}

// The enabled schedule that runs next, as {entry, run}, from each entry's
// server-worked next run.
function nextSchedule(entries) {
  let best = null;
  entries.forEach(function (entry) {
    const run = nextRun(entry);
    if (run && (!best || run.at < best.run.at)) best = { entry: entry, run: run };
  });
  return best;
}

// The schedule's action as a verb phrase for the "Next:" line.
const NEXT_VERBS = {
  disarm: 'Disarm',
  partial: 'Arm partial',
  perimeter: 'Arm perimeter',
  arm: 'Arm full',
};

// The glance card's one schedule line: what the alarm does next on its
// own, so "will it arm tonight?" needs no tap. Hidden with no schedule on.
// index.html draws it as "Next: —"; until the schedules have been read it stays
// that way, so the glance card does not grow when they land (LAYOUT-10).
let schedulesRead = false;

function renderNextSchedule() {
  if (!els.securityNext) return;
  const next = nextSchedule(state.securitySchedules);
  if (!next) {
    if (!schedulesRead) return;
    els.securityNext.hidden = true;
    els.securityNext.textContent = '';
    return;
  }
  // A recurring run is at most a week off, so its weekday is enough; a
  // one-off can be any date.
  const words = dateWords(next.run.date);
  let day = words + ' ';
  if (words === 'Today') day = '';
  else if (words === 'Tomorrow') day = 'tomorrow ';
  else if (!next.entry.date) day = DAYS[(new Date(next.run.date + 'T00:00:00').getDay() + 6) % 7][1] + ' ';
  els.securityNext.textContent = 'Next: ' + NEXT_VERBS[next.entry.action] + ' ' + day + 'at ' + next.run.time;
  els.securityNext.hidden = false;
}

const fields = scheduleFields({
  root: els.securityScheduleFields,
  prefix: 'securitySchedule',
  defaultTime: '21:00',
});

const scheduleEditor = denseListEditor({
  requireLoad: true,
  dialog: els.securityScheduleDialog,
  addButton: els.securityScheduleAdd,
  closeButton: els.securityScheduleEditorClose,
  saveButton: els.securityScheduleSave,
  deleteButton: els.securityScheduleDelete,
  titleEl: els.securityScheduleEditorTitle,
  listEl: els.securitySchedules,
  focusEl: fields.timeEl,
  rowIdAttr: 'data-schedule-id',
  titles: { add: 'Add schedule', edit: 'Edit schedule' },
  deleteConfirm: {
    title: 'Delete this alarm schedule?',
    message: 'This schedule will be removed permanently.',
  },
  toasts: { saved: 'Schedules saved', failed: "Couldn't save schedules" },
  notice: lateOneOffNotice,
  defaults: scheduleDefaults,
  stage: function (source) {
    return { ...source, days: source.days.slice() };
  },
  getEntries: function () { return state.securitySchedules; },
  setEntries: function (entries) { state.securitySchedules = entries; },
  normalize: normalizedSchedules,
  render: renderSchedules,
  populate: function (staged) {
    fields.populate(staged);
    els.securityScheduleAction.value = staged.action;
  },
  collect: function (staged) {
    fields.collect(staged);
    staged.action = ACTIONS.includes(els.securityScheduleAction.value)
      ? els.securityScheduleAction.value : 'arm';
  },
  endpoint: '/api/security/schedules',
  bodyKey: 'entries',
});

export function renderSchedules() {
  if (!els.securitySchedules || !els.securitySchedulesNote) return;
  els.securitySchedules.innerHTML = '';
  state.securitySchedules = normalizedSchedules();
  renderScheduleCount();
  renderNextSchedule();
  if (!state.securitySchedules.length) {
    els.securitySchedulesNote.hidden = false;
    els.securitySchedulesNote.textContent = 'No alarm schedules.';
    return;
  }
  els.securitySchedulesNote.hidden = true;

  state.securitySchedules.forEach(function (entry, idx) {
    const toggle = buildToggle('alarm-schedule-enabled', entry.enabled, function (on) {
      const proposed = state.securitySchedules.map(function (schedule, scheduleIndex) {
        return scheduleIndex === idx ? { ...schedule, enabled: on } : schedule;
      });
      scheduleEditor.save(proposed);
    }, 'security.schedule-row-enabled');
    toggle.setAttribute('aria-label', 'Enable schedule at ' + entry.time);
    const row = rowEl({
      title: entry.time,
      meta: rowSummary(entry, [ACTION_LABELS[entry.action]], []),
      tail: rowTail(entry),
      openLabel: 'Edit schedule at ' + entry.time,
      onOpen: function (main) { scheduleEditor.open(idx, main); },
      trail: toggle,
    });
    row.dataset.scheduleId = entry.id;
    els.securitySchedules.appendChild(row);
  });
}

export async function loadSecuritySchedules() {
  if (!els.securitySchedules) return;
  try {
    const body = await jsonApi('/api/security/schedules');
    state.securitySchedules = (body && body.entries) || [];
    scheduleEditor.setLoaded(true);
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    state.securitySchedules = [];
    scheduleEditor.setLoaded(false);
    if (els.securitySchedulesNote) {
      els.securitySchedulesNote.hidden = false;
      els.securitySchedulesNote.textContent = friendlyError(exc, 'Failed to load schedules.');
    }
  }
  schedulesRead = true;
  renderSchedules();
}

export function wireSecuritySchedules() {
  if (!els.securityScheduleAdd || !els.securityScheduleDialog) return;
  ACTIONS.forEach(function (name) {
    const option = document.createElement('option');
    option.value = name;
    option.textContent = ACTION_LABELS[name];
    els.securityScheduleAction.appendChild(option);
  });
  scheduleEditor.wire();
}
