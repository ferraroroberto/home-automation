/* Daily blind up/down schedule editor and the alarm-pairing
 * switch.
 *
 * Lives in the Blind schedule sheet, opened from the Schedule row of
 * the Devices tab's Blinds group, whose meta line says how many entries are on
 * and whether the blinds follow the alarm. The same shape as the
 * alarm-schedule editor (security-schedules.js):
 * summary rows + a staged edit dialog through the shared denseListEditor,
 * persisted as one list via GET/PUT /api/blinds/schedules. The server-side
 * engine (app/webapp/blind_schedules.py) fires due entries through the same
 * parallel group move as the card's All up / All down buttons.
 *
 * Each entry adds two things to the shared schedule fields
 * (schedule-editor.js) and its Up / Down action:
 * which blinds it moves (none picked = every blind) and a presence condition
 * judged at fire time (always / someone home / nobody home).
 */

'use strict';

import { state, els, toast } from '../shared/state.js';
import { jsonApi, isAuthRequired, reportActionFailure } from '../shared/api.js';
import { buildToggle, setToggleState, wireToggle } from '../widgets/toggle.js';
import { denseListEditor } from '../widgets/dense-editor.js';
import { rowEl } from '../widgets/row.js';
import { friendlyError } from '../shared/format.js';
import { sheet } from '../widgets/sheet.js';
import { ALL_DAYS } from '../shared/days.js';
import {
  lateOneOffNotice, rowSummary, rowTail, scheduleEntry, scheduleFields,
} from '../widgets/schedule-editor.js';

const ACTION_LABELS = { open: 'Up', close: 'Down' };
const PRESENCE_LABELS = { any: '', home: 'Someone home', away: 'Nobody home' };

function scheduleDefaults() {
  return {
    id: 'blind-schedule-' + Date.now().toString(36),
    enabled: true,
    time: '08:00',
    days: ALL_DAYS.slice(),
    date: null,
    action: 'open',
    targets: [],
    presence: 'any',
  };
}

function normalizedSchedules(entries) {
  return (entries || state.blindSchedules || []).map(function (entry, idx) {
    return {
      ...scheduleEntry(entry, 'blind-schedule-' + (idx + 1), '08:00'),
      action: ACTION_LABELS[entry.action] ? entry.action : 'open',
      targets: Array.isArray(entry.targets) ? entry.targets.slice() : [],
      presence: Object.prototype.hasOwnProperty.call(PRESENCE_LABELS, entry.presence)
        ? entry.presence : 'any',
    };
  });
}

// The blinds known to the Blinds card (GET /api/tuya, loaded by plugs.js on
// the same tab), in the card's own name order.
function knownBlinds() {
  return state.plugs
    .filter(function (d) { return d.has_cover === true; })
    .map(function (d) { return { id: d.device_id, name: d.display_name || d.name || d.device_id }; })
    .sort(function (a, b) { return a.name.localeCompare(b.name); });
}

function blindName(id) {
  const blind = knownBlinds().find(function (b) { return b.id === id; });
  return blind ? blind.name : 'Removed blind';
}

function targetsSummary(targets) {
  if (!targets.length) return 'All blinds';
  if (targets.length === 1) return blindName(targets[0]);
  return targets.length + ' blinds';
}

function entryMeta(entry) {
  return rowSummary(entry, [ACTION_LABELS[entry.action]],
    [PRESENCE_LABELS[entry.presence], targetsSummary(entry.targets)]);
}

function chip(text, active, onClick) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'alarm-schedule-day' + (active ? ' active' : '');
  btn.dataset.track = 'blind-schedule.chip';
  btn.textContent = text;
  btn.setAttribute('aria-pressed', active ? 'true' : 'false');
  btn.addEventListener('click', onClick);
  return btn;
}

// "All blinds" is the empty target list; picking a blind narrows it, and
// un-picking the last one falls back to all. A target no longer in
// devices.json still shows (pressed) so it can be removed.
function renderEditorTargets() {
  const staged = scheduleEditor.staged;
  if (!els.blindScheduleTargets || !staged) return;
  els.blindScheduleTargets.innerHTML = '';
  els.blindScheduleTargets.appendChild(chip('All blinds', !staged.targets.length, function () {
    staged.targets = [];
    renderEditorTargets();
  }));
  const known = knownBlinds();
  const ids = known.map(function (b) { return b.id; });
  const options = known.concat(staged.targets
    .filter(function (id) { return !ids.includes(id); })
    .map(function (id) { return { id: id, name: 'Removed blind' }; }));
  options.forEach(function (blind) {
    els.blindScheduleTargets.appendChild(chip(blind.name, staged.targets.includes(blind.id), function () {
      const pos = staged.targets.indexOf(blind.id);
      if (pos >= 0) staged.targets.splice(pos, 1);
      else staged.targets.push(blind.id);
      renderEditorTargets();
    }));
  });
}

const fields = scheduleFields({
  root: els.blindScheduleFields,
  prefix: 'blindSchedule',
  defaultTime: '08:00',
});

const scheduleEditor = denseListEditor({
  requireLoad: true,
  dialog: els.blindScheduleDialog,
  addButton: els.blindScheduleAdd,
  closeButton: els.blindScheduleEditorClose,
  saveButton: els.blindScheduleSave,
  deleteButton: els.blindScheduleDelete,
  titleEl: els.blindScheduleEditorTitle,
  listEl: els.blindSchedules,
  focusEl: fields.timeEl,
  rowIdAttr: 'data-blind-schedule-id',
  titles: { add: 'Add schedule', edit: 'Edit schedule' },
  deleteConfirm: {
    title: 'Delete this blind schedule?',
    message: 'This schedule will be removed permanently.',
  },
  toasts: { saved: 'Schedules saved', failed: "Couldn't save schedules" },
  notice: lateOneOffNotice,
  defaults: scheduleDefaults,
  stage: function (source) {
    return Object.assign({}, source, { days: source.days.slice(), targets: source.targets.slice() });
  },
  getEntries: function () { return state.blindSchedules; },
  setEntries: function (entries) { state.blindSchedules = entries; },
  normalize: normalizedSchedules,
  render: renderBlindSchedules,
  populate: function (staged) {
    fields.populate(staged);
    els.blindScheduleAction.value = staged.action;
    els.blindSchedulePresence.value = staged.presence;
    renderEditorTargets();
  },
  collect: function (staged) {
    fields.collect(staged);
    staged.action = ACTION_LABELS[els.blindScheduleAction.value] ? els.blindScheduleAction.value : 'open';
    staged.presence = Object.prototype.hasOwnProperty.call(PRESENCE_LABELS, els.blindSchedulePresence.value)
      ? els.blindSchedulePresence.value : 'any';
  },
  endpoint: '/api/blinds/schedules',
  bodyKey: 'entries',
});

// The Schedule row's meta: entries on, and the alarm pairing when it is on.
// Blank until both have been read (never a guessed "None").
let schedulesRead = false;
let followAlarm = null;

function renderScheduleMeta() {
  if (!els.blindSchedulesMeta || !els.blindSchedulesTail) return;
  if (!schedulesRead) {
    els.blindSchedulesMeta.textContent = '';
    els.blindSchedulesTail.textContent = '';
    return;
  }
  const on = state.blindSchedules.filter(function (e) { return e.enabled; }).length;
  els.blindSchedulesMeta.textContent = followAlarm === true ? 'Follows alarm' : '';
  els.blindSchedulesTail.textContent = state.blindSchedules.length ? on + ' on' : 'None';
}

export function renderBlindSchedules() {
  if (!els.blindSchedules || !els.blindSchedulesNote) return;
  els.blindSchedules.innerHTML = '';
  state.blindSchedules = normalizedSchedules();
  renderScheduleMeta();
  if (!state.blindSchedules.length) {
    els.blindSchedulesNote.hidden = false;
    els.blindSchedulesNote.textContent = 'No blind schedules.';
    return;
  }
  els.blindSchedulesNote.hidden = true;
  const sorted = state.blindSchedules
    .map(function (entry, idx) { return { entry: entry, idx: idx }; })
    .sort(function (a, b) { return a.entry.time.localeCompare(b.entry.time); });
  sorted.forEach(function (item) {
    const entry = item.entry;
    const toggle = buildToggle('blind-schedule-enabled', entry.enabled, function (on) {
      scheduleEditor.save(state.blindSchedules.map(function (schedule, index) {
        return index === item.idx ? Object.assign({}, schedule, { enabled: on }) : schedule;
      }));
    }, 'devices.blind-schedule-row-enabled');
    toggle.setAttribute('aria-label', 'Enable blind schedule at ' + entry.time);
    const row = rowEl({
      title: entry.time,
      meta: entryMeta(entry),
      tail: rowTail(entry),
      openLabel: 'Edit blind schedule at ' + entry.time,
      onOpen: function (main) { scheduleEditor.open(item.idx, main); },
      trail: toggle,
    });
    row.dataset.blindScheduleId = entry.id;
    els.blindSchedules.appendChild(row);
  });
}

// The "Follow the automatic alarm" switch: read on entry, written on
// tap, rolled back when the save fails so the switch never shows a state the
// server does not hold.
async function loadAlarmPairing() {
  if (!els.blindsFollowAlarm) return;
  try {
    const body = await jsonApi('/api/blinds/alarm-pairing');
    followAlarm = !!(body && body.follow_alarm);
    setToggleState(els.blindsFollowAlarm, followAlarm);
    renderScheduleMeta();
  } catch (exc) {
    if (!isAuthRequired(exc)) reportActionFailure(exc, "Couldn't read the alarm pairing");
  }
}

async function saveAlarmPairing(on) {
  try {
    const body = await jsonApi('/api/blinds/alarm-pairing', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ follow_alarm: on }),
    });
    followAlarm = !!(body && body.follow_alarm);
    setToggleState(els.blindsFollowAlarm, followAlarm);
    renderScheduleMeta();
    toast(on ? 'Blinds follow the alarm' : 'Blinds no longer follow the alarm', 'success');
  } catch (exc) {
    setToggleState(els.blindsFollowAlarm, !on);
    reportActionFailure(exc, "Couldn't save the alarm pairing");
  }
}

export async function loadBlindSchedules() {
  if (!els.blindSchedules) return;
  try {
    const body = await jsonApi('/api/blinds/schedules');
    state.blindSchedules = (body && body.entries) || [];
    schedulesRead = true;
    scheduleEditor.setLoaded(true);
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    state.blindSchedules = [];
    scheduleEditor.setLoaded(false);
    if (els.blindSchedulesNote) {
      els.blindSchedulesNote.hidden = false;
      els.blindSchedulesNote.textContent = friendlyError(exc, 'Failed to load blind schedules.');
    }
    return;
  }
  renderBlindSchedules();
}

// The list changes only through this editor, so one read per visit to the
// Devices tab is enough — no polling.
export function onBlindSchedulesTab(tab) {
  if (tab !== 'iot') return;
  loadBlindSchedules();
  loadAlarmPairing();
}

// The sheet (sheet.js, instant): a row's switch and the alarm pairing save
// as they change; Add / Edit open the staged editor on top; Done closes.
const schedulesSheet = sheet(els.blindSchedulesSheet, {
  model: 'instant',
  closeButton: els.blindSchedulesSheetClose,
  doneButton: els.blindSchedulesSheetDone,
});

export function wireBlindSchedules() {
  if (!els.blindScheduleAdd || !els.blindScheduleDialog) return;
  if (els.blindSchedulesOpen) {
    els.blindSchedulesOpen.addEventListener('click', function () {
      schedulesSheet.open(els.blindSchedulesOpen);
    });
  }
  wireToggle(els.blindsFollowAlarm, saveAlarmPairing);
  // Blind names come from GET /api/tuya; re-render once they land so a
  // single-blind row shows the blind's name rather than "Removed blind".
  // Only then: a re-render on every 15 s Plugs poll would rebuild rows under
  // the user's finger.
  document.addEventListener('plugs:rendered', function () {
    if (state.blindSchedules.some(function (e) { return e.targets.length === 1; })) {
      renderBlindSchedules();
    }
  });
  scheduleEditor.wire();
}
