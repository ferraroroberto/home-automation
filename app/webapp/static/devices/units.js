/* AC / units — the AC tab's rows, Home's AC rows and the unit sheet.
 *
 * Split out of main.js — the one domain
 * module following the pattern every sibling domain uses (security.js → security-alarm/schedules/scene/override/notify.js,
 * network.js → network-devices/wifi/dhcp.js). main.js keeps boot wiring,
 * theme toggle, nav-debug init, and login; everything unit/AC-specific lives
 * here.
 *
 * The AC tab uses the shared parts. Both tabs
 * draw a unit with one row renderer (row.js): power is the row's switch, and
 * tapping the row opens the unit sheet. The setpoint lives
 * in the sheet, and the sheet is an instant one (sheet.js), so each change is
 * sent as it is made, like the switch on the row; Done only closes. The sheet's
 * main page holds the daily controls (setpoint, power, mode, fan); the rarer
 * settings (vanes, the temperature rule, schedules, the name) are settings
 * rows that open a page of the same sheet. The Schedules page and its editor
 * are ac-schedules.js.
 */

'use strict';

import {
  state,
  els,
  toast,
  modeIcon,
  HOME_PINNED_UNITS_KEY,
} from '../shared/state.js';
import { icon } from '../_vendored/shell/icons/icons.js';
import { chipEl } from '../widgets/chip.js';
import { jsonApi, isAuthRequired, reportActionFailure } from '../shared/api.js';
import { toggleMarkup, setToggleState, isToggleOn, wireToggle } from '../widgets/toggle.js';
import { createTabLoader, createViewState, ViewState, renderFeedback, staleText } from '../shared/view-state.js';
import { createPoller } from '../shared/poll.js';
import { rowEl } from '../widgets/row.js';
import { sheet } from '../widgets/sheet.js';
import { setHeadPart } from '../shared/head-status.js';
import { persistedPref } from '../shared/persisted-pref.js';
import {
  tempRange,
  fmtTemp,
  fmtTempShort,
  fmtBoostDelta,
  optionLabel,
  modeLabel,
  ruleTargetForMode,
  activeRuleTarget,
  isOffline,
  displayLabel,
} from './unit-format.js';
import { overrideLine } from './unit-override.js';
import { unitById, fillSelect, numOrNull } from './unit-fields.js';
import {
  scheduleSummary,
  resetAcSchedules,
  loadAcSchedules,
  renderAcSchedules,
  wireAcSchedules,
} from './ac-schedules.js';
import { loadAcPresets, wireAcPresets } from './ac-presets.js';
import { wireAcDayPlan } from './ac-day-plan.js';
import { showTab } from '../tabs.js';

// A burst of − / + taps sends one setpoint, this long after the last tap, so
// three taps are one cloud write rather than three racing ones.
const SETPOINT_SETTLE_MS = 600;
const MODE_STATES = { Heat: 'heating', Cool: 'cooling', Automatic: 'auto', Dry: 'drying', Fan: 'fan only' };

const acView = createViewState('units');

// The units pinned to Home: ids in this browser's storage, a viewing
// preference like the "show hidden" flags rather than a house setting.
const pinnedPref = persistedPref(HOME_PINNED_UNITS_KEY);

// The open sheet's temperature rule, read on open (GET …/rule): null until it
// lands, so a summary never claims a value it hasn't read.
let currentRule = null;
// A setpoint the user has dialled but the unit hasn't confirmed yet.
let pendingSetpoint = null;
let setpointTimer = null;
// Text and number fields save on change (blur); a close that beats the blur
// still saves what was typed.
let nameDirty = false;
let ruleDirty = false;

function renderAcFeedback() {
  if (!els.paneAc) return;
  renderFeedback(acView, els.acFeedback, {
    paneEl: els.paneAc,
    ariaBusy: true,
    icon: 'snowflake',
    loadingIcon: 'refresh-cw',
    loadingLabel: 'Reading AC units…',
    emptyLabel: 'No AC units configured',
    errorLabel: 'AC units unavailable',
    snapshotKey: 'units',
    onRetry: function () { loadUnits(); },
  });
}

// --------------------------------------------------------------- helpers
// Whether a command to the unit can be sent now: not while it is offline,
// and not from a restored snapshot or a failed poll (the readings are old).
function canCommand(unit) {
  return !isOffline(unit) && acView.state !== ViewState.STALE;
}

function pinnedIds() {
  try {
    const ids = JSON.parse(pinnedPref.read() || '[]');
    return Array.isArray(ids) ? ids.filter(function (id) { return typeof id === 'string'; }) : [];
  } catch (_e) {
    return [];
  }
}

function isPinned(unitId) {
  return pinnedIds().indexOf(unitId) !== -1;
}

function setPinned(unitId, on) {
  const rest = pinnedIds().filter(function (id) { return id !== unitId; });
  if (on) rest.push(unitId);
  pinnedPref.write(rest.length ? JSON.stringify(rest) : null);
}

// What Home lists: the pinned units that still exist, or every unit while
// none are pinned (a stale pin never leaves Home without its AC rows).
function homeUnits() {
  const ids = pinnedIds();
  const pinned = sortedUnits().filter(function (u) { return ids.indexOf(u.unit_id) !== -1; });
  return pinned.length ? pinned : sortedUnits();
}

function sortedUnits() {
  return state.units.slice().sort(function (a, b) {
    return displayLabel(a).localeCompare(displayLabel(b));
  });
}

// --------------------------------------------------- write + re-render
async function applyControl(unitId, patch) {
  try {
    toast('Sending…', 'pending');
    const updated = await jsonApi('/api/units/' + encodeURIComponent(unitId), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
    state.units = state.units.map(function (u) {
      return u.unit_id === updated.unit_id ? updated : u;
    });
    renderAll();
    renderAcSummary();
    if (state.selectedId === updated.unit_id) renderSheet(updated);
    toast('Saved', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Failed');
  }
}

// End a unit's manual override: the server writes what the schedule wants now
// and answers with the unit's read-back, if it wrote anything.
async function resumeUnit(unitId) {
  try {
    toast('Sending…', 'pending');
    const res = await jsonApi('/api/units/' + encodeURIComponent(unitId) + '/resume', { method: 'POST' });
    state.units = state.units.map(function (u) {
      return u.unit_id === unitId ? res.unit || Object.assign({}, u, { override: null }) : u;
    });
    renderUnits();
    if (state.selectedId === unitId) {
      renderSheet(unitById(unitId));
      els.detailName.focus();  // the button that had the focus is gone
    }
    toast('Resumed', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Failed to resume');
  }
}

function unitOverrideLine(unit) {
  return overrideLine(unit, displayLabel(unit) || 'Unit', {
    disabled: acView.state === ViewState.STALE,
    onResume: function () { resumeUnit(unit.unit_id); },
  });
}

// ------------------------------------------------------------- the row
// The shared row (row.js): the mode glyph in the avatar, badged while
// the unit runs and when it is offline; the name; one meta line with the room
// and set temperatures (and the rule's room target while it steers); the power
// switch as the one trailing item. An exception closes the meta line as a
// chip: Offline (attention), or Boost while the solar boost runs (accent).
// A unit changed by hand carries the override dot and line (unit-override.js).
// Home and the AC tab draw the same row, and both open the same sheet.
function acRow(u) {
  const on = u.power === true;
  const offline = isOffline(u);
  const label = displayLabel(u) || 'Unit';
  const toggle = document.createElement('button');
  toggle.type = 'button';
  toggle.className = 'toggle ac-line-toggle' + (on ? ' on' : '');
  toggle.dataset.track = 'ac.power';
  toggle.setAttribute('role', 'switch');
  toggle.setAttribute('aria-checked', on ? 'true' : 'false');
  toggle.setAttribute('aria-label', 'Power ' + label);
  toggle.innerHTML = toggleMarkup(on);
  toggle.disabled = !canCommand(u);
  toggle.addEventListener('click', function () {
    applyControl(u.unit_id, { power: !on });
  });

  const room = fmtTemp(u.room_temperature);
  const rule = u.temperature_rule || {};
  let meta = 'Last read ' + room;
  let chip = null;
  if (offline) {
    chip = chipEl('Offline', 'attention', 'ac-line-offline');
  } else {
    // Room → set, the arrow a Lucide glyph with words for a screen reader.
    meta = document.createElement('span');
    meta.innerHTML = 'Room ' + room + icon('arrow-right', 'row-meta-arrow') +
      '<span class="visually-hidden"> to </span>' + fmtTemp(u.set_temperature);
    // Live "currently boosted" state: automation, not a user action,
    // so it is a chip on the row; the signed delta makes the rule →
    // set-to maths legible. While it runs, the chip carries the rule's story.
    const ruleTarget = activeRuleTarget(u);
    // Flagged by the engine as on but not running: the most actionable
    // state, and the rule is not steering it meanwhile.
    if (u.idle === true) {
      chip = chipEl('Idle', 'attention', 'ac-line-idle');
    } else if (rule.boost_active) {
      chip = chipEl(rule.boost_delta_c == null ? 'Boost' : 'Boost ' + fmtBoostDelta(rule.boost_delta_c),
        'accent', 'ac-line-boost');
    } else if (ruleTarget != null && !u.override) {
      meta.appendChild(document.createTextNode(' · rule ' + fmtTemp(ruleTarget)));
    }
  }
  const row = rowEl({
    className: 'ac-row',
    track: 'ac.row',
    glyph: modeIcon(u.operation_mode),
    badge: offline ? 'down' : (on ? 'up' : null),
    mark: Boolean(u.override),
    note: unitOverrideLine(u),
    title: label,
    meta: meta,
    chip: chip,
    onOpen: function (btn) { openDetail(u.unit_id, btn); },
    trail: toggle,
  });
  row.dataset.unitId = u.unit_id;
  return row;
}

function unitList(units) {
  const list = document.createElement('ul');
  list.className = 'action-rows';
  units.forEach(function (u) { list.appendChild(acRow(u)); });
  return list;
}

// The AC tab: the units as rows in one card. The pane's own feedback block
// (loading, empty, unavailable, stale) speaks when there is nothing to list.
function renderAll() {
  renderAcFeedback();
  if (!els.acUnits) return;
  els.acUnits.innerHTML = '';
  els.acUnits.hidden = !state.units.length;
  if (state.units.length) els.acUnits.appendChild(unitList(sortedUnits()));
}

// ------------------------------------- Home's Climate group
// The AC tab's rows, under a group head whose meta is the AC header's plain
// fact ("2 running").
function renderAcSummary() {
  const list = els.acSummaryList;
  list.innerHTML = '';
  if (els.acAllUnits) els.acAllUnits.hidden = true;
  renderAcHead();
  if (!state.units.length) {
    const empty = document.createElement('p');
    empty.className = 'muted small group-note ac-summary-empty';
    if (acView.state === ViewState.LOADING) empty.textContent = 'Reading AC units…';
    else if (acView.state === ViewState.ERROR) empty.textContent = 'AC units unavailable.';
    else empty.textContent = 'No AC units configured.';
    list.appendChild(empty);
    return;
  }
  const shown = homeUnits();
  const filtered = shown.length < state.units.length;
  list.appendChild(unitList(shown));
  if (els.acAllUnits) {
    els.acAllUnits.hidden = !filtered;
    els.acAllUnits.textContent = 'All ' + state.units.length + ' AC units';
  }
  if (acView.state === ViewState.STALE) {
    const note = document.createElement('p');
    note.className = 'muted small snapshot-note ac-snapshot-note';
    note.textContent = staleText(acView, 'units');
    list.appendChild(note);
  }
}

// The AC header's live line (head-status.js): units offline in
// attention, else how many are running. Only from a live read: a restored
// snapshot or a failed poll says nothing rather than an old count.
function renderAcHead() {
  if (acView.state !== ViewState.READY && acView.state !== ViewState.EMPTY) {
    setHeadPart('ac', 'units', null);
    if (els.climateMeta) els.climateMeta.textContent = '';
    return;
  }
  const offline = state.units.filter(isOffline).length;
  const running = state.units.filter(function (u) {
    return u.power === true && !isOffline(u);
  }).length;
  const fact = state.units.length ? running + ' running' : 'No units';
  setHeadPart('ac', 'units', {
    exceptions: offline ? [{ text: offline + ' offline', tone: 'attention' }] : [],
    fact: fact,
  });
  // Offline units carry their own chip on their row. The group counts what it
  // lists, so a pinned subset never reads as the whole house.
  const listedRunning = homeUnits().filter(function (u) {
    return u.power === true && !isOffline(u);
  }).length;
  if (els.climateMeta) {
    els.climateMeta.textContent = state.units.length ? listedRunning + ' running' : fact;
  }
}

// ------------------------------------------------------------ the sheet
const unitSheet = sheet(els.detail, {
  model: 'instant',
  closeButton: els.detailClose,
  doneButton: els.detailDone,
  // A command's read-back re-renders the rows under the sheet, so the row
  // that opened it is usually gone by now: focus its replacement.
  fallbackFocus: function () {
    if (!state.selectedId) return null;
    const rows = document.querySelectorAll('.ac-row[data-unit-id="' + CSS.escape(state.selectedId) + '"] .action-row-main');
    return Array.from(rows).find(function (btn) { return btn.offsetParent !== null; }) || null;
  },
  onClose: function () {
    const id = state.selectedId;
    flushSetpoint();
    if (id && nameDirty) saveDisplayName(id);
    if (id && ruleDirty) saveRule(id);
    state.selectedId = null;
    currentRule = null;
    resetAcSchedules();
    showPage('main');
  },
});

function sheetPages() {
  return Array.from(els.detail.querySelectorAll('.unit-sheet-page'));
}

// One page of the sheet at a time. A settings row opens its page, the header
// then names the page and shows Back; the main page carries the unit's name.
function showPage(name) {
  let shown = null;
  sheetPages().forEach(function (page) {
    page.hidden = page.dataset.page !== name;
    if (!page.hidden) shown = page;
  });
  const main = name === 'main';
  els.detail.dataset.page = name;
  els.detailBack.hidden = main;
  const unit = state.selectedId ? unitById(state.selectedId) : null;
  els.detailName.textContent = main
    ? ((unit && displayLabel(unit)) || 'Unit')
    : ((shown && shown.dataset.title) || '');
}

function openPage(name) {
  showPage(name);
  if (name === 'name') els.detailDisplayName.focus();
  else els.detailBack.focus();
}

function backToMain() {
  const from = els.detail.dataset.page;
  showPage('main');
  const link = els.detail.querySelector('[data-page-to="' + from + '"]');
  if (link) link.focus();
}

// A segmented control (design.md: the selected segment is the state) of the
// unit's own options. `glyph(value)` draws a segment as an icon with its word
// kept for assistive tech; otherwise the segment is the word.
function renderSegmented(group, options, current, opts) {
  group.innerHTML = '';
  options.forEach(function (value) {
    // untracked-control-exempt: the segmented group (data-track="ac.mode" / "ac.fan" in ac-dialogs.html) counts clicks inside it
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'segmented-item';
    btn.dataset.value = value;
    btn.setAttribute('aria-pressed', value === current ? 'true' : 'false');
    const word = opts.label(value);
    if (opts.glyph) {
      btn.innerHTML = icon(opts.glyph(value)) + '<span class="visually-hidden"></span>';
      btn.lastChild.textContent = word;
      btn.title = word;
    } else {
      btn.textContent = word;
    }
    btn.disabled = opts.disabled;
    btn.addEventListener('click', function () {
      if (btn.getAttribute('aria-pressed') === 'true') return;
      opts.onPick(value);
    });
    group.appendChild(btn);
  });
}

function shownSetpoint(unit) {
  if (pendingSetpoint && pendingSetpoint.unitId === unit.unit_id) return pendingSetpoint.value;
  return unit.set_temperature == null ? null : Number(unit.set_temperature);
}

function renderSetpoint(unit) {
  const [tmin, tmax] = tempRange(unit).map(Number);
  const shown = shownSetpoint(unit);
  const live = canCommand(unit);
  els.detailSetTemp.textContent = fmtTemp(shown);
  els.detailTempDown.disabled = !live || (shown != null && shown <= tmin);
  els.detailTempUp.disabled = !live || (shown != null && shown >= tmax);
  const room = fmtTemp(unit.room_temperature);
  let line;
  if (isOffline(unit)) line = 'Last read ' + room;
  else if (unit.power !== true) line = 'Room ' + room + ' · off';
  else if (unit.idle === true) line = 'Room ' + room + ' · idle';
  else line = 'Room ' + room + ' · ' + (MODE_STATES[unit.operation_mode] || modeLabel(unit.operation_mode).toLowerCase());
  els.detailRoomLine.textContent = line;
  renderSheetOverride(unit);
}

// Redrawn only when it reads differently, so a poll never takes the focus off
// Resume.
function renderSheetOverride(unit) {
  const line = unitOverrideLine(unit);
  const shown = els.detailOverride.firstElementChild;
  els.detailOverride.hidden = !line;
  if (line && shown && shown.isEqualNode(line) && els.detailOverride.dataset.unitId === unit.unit_id) return;
  els.detailOverride.replaceChildren(...(line ? [line] : []));
  els.detailOverride.dataset.unitId = unit.unit_id;
}

function ruleSummary(unit) {
  const rule = currentRule || unit.temperature_rule || {};
  if (rule.enabled !== true) return 'Off';
  const parts = [];
  if (rule.cool_target != null) parts.push('Cool ' + fmtTempShort(rule.cool_target));
  if (rule.heat_target != null) parts.push((parts.length ? 'heat ' : 'Heat ') + fmtTempShort(rule.heat_target));
  if (!parts.length) parts.push('On');
  if (rule.boost_enabled) parts.push('boost');
  return parts.join(' · ');
}

function vanesSummary(unit) {
  const parts = [];
  if (unit.has_vane_vertical) parts.push(optionLabel(unit.vane_vertical));
  if (unit.has_vane_horizontal) parts.push(optionLabel(unit.vane_horizontal));
  return parts.join(' · ');
}

function renderLinkValues(unit) {
  els.detailVanesValue.textContent = vanesSummary(unit);
  els.detailRuleValue.textContent = ruleSummary(unit);
  els.detailSchedValue.textContent = scheduleSummary(unit);
  els.detailNameValue.textContent = displayLabel(unit) || 'Unit';
}

// Everything the sheet shows that comes from the unit itself. Called on open,
// after each command's read-back and on every poll while the sheet is open, so
// a unit dropping offline inerts its controls. It never touches the
// name and rule fields, which the user may be typing into.
function renderSheet(unit) {
  const live = canCommand(unit);
  if (els.detail.dataset.page === 'main' || !els.detail.dataset.page) {
    els.detailName.textContent = displayLabel(unit) || 'Unit';
  }
  els.detailOffline.hidden = !isOffline(unit);
  renderSetpoint(unit);

  setToggleState(els.detailPower, unit.power === true);
  els.detailPower.disabled = !live;
  setToggleState(els.detailPin, isPinned(unit.unit_id));

  renderSegmented(els.detailMode, unit.operation_modes || [], unit.operation_mode, {
    label: modeLabel,
    glyph: modeIcon,
    disabled: !live,
    onPick: function (mode) { applyControl(unit.unit_id, { operation_mode: mode }); },
  });

  const fans = unit.fan_speeds || [];
  els.detailFanSpeedRow.hidden = !fans.length;
  // design.md: a segmented control holds 2-5 peers; more is a select.
  const fanAsSelect = fans.length > 5;
  els.detailFanSpeed.hidden = fanAsSelect;
  els.detailFanSelect.hidden = !fanAsSelect;
  if (fanAsSelect) {
    fillSelect(els.detailFanSelect, fans, unit.fan_speed);
    els.detailFanSelect.disabled = !live;
  } else {
    renderSegmented(els.detailFanSpeed, fans, unit.fan_speed, {
      label: optionLabel,
      disabled: !live,
      onPick: function (fan) { applyControl(unit.unit_id, { fan_speed: fan }); },
    });
  }

  els.detailVanesLink.hidden = !unit.has_vane_vertical && !unit.has_vane_horizontal;
  els.detailVaneVerticalRow.hidden = !unit.has_vane_vertical;
  if (unit.has_vane_vertical) fillSelect(els.detailVaneVertical, unit.vane_vertical_options || [], unit.vane_vertical);
  els.detailVaneHorizontalRow.hidden = !unit.has_vane_horizontal;
  if (unit.has_vane_horizontal) fillSelect(els.detailVaneHorizontal, unit.vane_horizontal_options || [], unit.vane_horizontal);
  els.detailVaneVertical.disabled = !live;
  els.detailVaneHorizontal.disabled = !live;

  renderLinkValues(unit);
}

function openDetail(unitId, trigger) {
  const unit = unitById(unitId);
  if (!unit) return;
  state.selectedId = unitId;
  currentRule = null;
  resetAcSchedules();
  nameDirty = false;
  ruleDirty = false;
  showPage('main');
  els.detailDisplayName.value = unit.display_name || '';
  els.detailDisplayName.placeholder = unit.name || 'Custom label…';
  els.detailOriginalName.textContent = 'Original name: ' + (unit.name || '—');
  // Until the saved rule and schedules are read, nothing on their pages may
  // save: a write built on blank fields or an empty list would erase them.
  setRuleFieldsEnabled(false);
  renderAcSchedules();
  renderSheet(unit);
  unitSheet.open(trigger);
  loadAutomation(unitId);
}

// --------------------------------------------------------- the setpoint
// The sheet's stepper shows the pending value until the unit's read-back
// replaces it.
function refreshSetpoint(unit) {
  if (state.selectedId === unit.unit_id) renderSetpoint(unit);
}

function nudgeSetpoint(unitId, direction) {
  const unit = unitId ? unitById(unitId) : null;
  if (!unit || !canCommand(unit)) return;
  // One pending dial at a time: another unit's is sent before this one starts.
  if (pendingSetpoint && pendingSetpoint.unitId !== unitId) flushSetpoint();
  const [tmin, tmax] = tempRange(unit).map(Number);
  const step = Number(unit.temp_step) || 0.5;
  const shown = shownSetpoint(unit);
  const base = shown == null ? tmin : shown;
  const next = Math.min(Math.max(Math.round((base + direction * step) * 10) / 10, tmin), tmax);
  if (next === base) return;
  pendingSetpoint = { unitId: unit.unit_id, value: next };
  refreshSetpoint(unit);
  clearTimeout(setpointTimer);
  setpointTimer = setTimeout(flushSetpoint, SETPOINT_SETTLE_MS);
}

// Send the dialled setpoint now (the settle timer, or the sheet closing). The
// dialled value stays on screen until the unit's read-back replaces it.
function flushSetpoint() {
  clearTimeout(setpointTimer);
  setpointTimer = null;
  const pending = pendingSetpoint;
  if (!pending || pending.sent) return;
  const unit = unitById(pending.unitId);
  if (!unit || pending.value === Number(unit.set_temperature)) {
    pendingSetpoint = null;
    if (unit) refreshSetpoint(unit);
    return;
  }
  pending.sent = true;
  applyControl(pending.unitId, { set_temperature: pending.value }).finally(function () {
    if (pendingSetpoint !== pending) return;
    pendingSetpoint = null;
    const now = unitById(pending.unitId);
    if (now) refreshSetpoint(now);
  });
}

// ------------------------------------------------- name, rule, schedules
// Load the saved rule + schedules for the open unit. Failures stay quiet (the
// auth overlay handles 401): the summaries stay blank rather than guessed.
async function loadAutomation(unitId) {
  try {
    const rule = await jsonApi('/api/units/' + encodeURIComponent(unitId) + '/rule');
    if (state.selectedId !== unitId) return;
    currentRule = rule;
    fillRuleFields(rule);
    setRuleFieldsEnabled(true);
  } catch (exc) {
    if (isAuthRequired(exc)) return;
  }
  await loadAcSchedules(unitId);
  const unit = unitById(unitId);
  if (unit && state.selectedId === unitId) renderLinkValues(unit);
}

function setRuleFieldsEnabled(enabled) {
  [els.ruleEnabled, els.ruleCoolTarget, els.ruleHeatTarget, els.ruleWeekendCoolTarget,
    els.ruleWeekendHeatTarget, els.ruleBoostEnabled, els.ruleBoostOffset,
    els.ruleEarlyStartEnabled]
    .forEach(function (field) { field.disabled = !enabled; });
}

function fillRuleFields(rule) {
  setToggleState(els.ruleEnabled, rule.enabled === true);
  els.ruleCoolTarget.value = rule.cool_target == null ? '' : rule.cool_target;
  els.ruleHeatTarget.value = rule.heat_target == null ? '' : rule.heat_target;
  els.ruleWeekendCoolTarget.value = rule.weekend_cool_target == null ? '' : rule.weekend_cool_target;
  els.ruleWeekendHeatTarget.value = rule.weekend_heat_target == null ? '' : rule.weekend_heat_target;
  setToggleState(els.ruleBoostEnabled, rule.boost_enabled === true);
  els.ruleBoostOffset.value = rule.boost_offset_c == null ? '' : rule.boost_offset_c;
  setToggleState(els.ruleEarlyStartEnabled, rule.early_start_enabled === true);
}

async function saveDisplayName(unitId) {
  nameDirty = false;
  const newName = els.detailDisplayName.value.trim();
  const unit = unitById(unitId);
  if (!unit || newName === (unit.display_name || '')) return;
  try {
    await jsonApi('/api/units/' + encodeURIComponent(unitId) + '/display_name', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ display_name: newName }),
    });
    state.units = state.units.map(function (u) {
      if (u.unit_id !== unitId) return u;
      return Object.assign({}, u, { display_name: newName || null });
    });
    renderAll();
    renderAcSummary();
    const updated = unitById(unitId);
    if (updated && state.selectedId === unitId) renderLinkValues(updated);
    toast('Name saved', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Failed to save name');
  }
}

async function saveRule(unitId) {
  ruleDirty = false;
  const payload = {
    enabled: isToggleOn(els.ruleEnabled),
    cool_target: numOrNull(els.ruleCoolTarget),
    heat_target: numOrNull(els.ruleHeatTarget),
    weekend_cool_target: numOrNull(els.ruleWeekendCoolTarget),
    weekend_heat_target: numOrNull(els.ruleWeekendHeatTarget),
    boost_enabled: isToggleOn(els.ruleBoostEnabled),
    // Not Optional server-side (always steers by a real offset) — fall back
    // to the same 2.0 default rather than sending null.
    boost_offset_c: numOrNull(els.ruleBoostOffset) == null ? 2.0 : numOrNull(els.ruleBoostOffset),
    early_start_enabled: isToggleOn(els.ruleEarlyStartEnabled),
  };
  try {
    await jsonApi('/api/units/' + encodeURIComponent(unitId) + '/rule', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    state.units = state.units.map(function (u) {
      if (u.unit_id !== unitId) return u;
      return Object.assign({}, u, {
        temperature_rule: {
          enabled: payload.enabled,
          active_target: ruleTargetForMode(payload, u.operation_mode),
          boost_enabled: payload.boost_enabled,
          boost_offset_c: payload.boost_offset_c,
          // Live engine state — saving the rule doesn't change it immediately.
          boost_active: (u.temperature_rule || {}).boost_active === true,
          boost_delta_c: (u.temperature_rule || {}).boost_delta_c,
        },
      });
    });
    loadAcPresets();  // the plan may now differ from the loaded preset
    if (state.selectedId === unitId) currentRule = payload;
    renderAll();
    renderAcSummary();
    const unit = unitById(unitId);
    if (unit && state.selectedId === unitId) renderLinkValues(unit);
    toast('Rule saved', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Failed to save rule');
  }
}

// --------------------------------------------------------------- boot
function renderUnits() {
  renderAll();
  renderAcSummary();
}

const unitsLoader = createTabLoader({
  url: '/api/units',
  scope: 'units',
  label: 'AC units',
  view: acView,
  hasData: function () { return state.units.length > 0; },
  apply: function (body) {
    state.units = (body && body.units) || [];
    return state.units.length > 0;
  },
  render: renderUnits,
  // An open sheet is not part of renderUnits(): refresh it from the new
  // read, so a unit that drops offline (or a poll that fails) inerts its
  // controls rather than leaving them live. Not run after a quiet
  // 401 return — the sign-in sheet is already up (api.js → showLogin).
  afterLoad: refreshOpenSheet,
});

export const loadUnits = unitsLoader.load;
export const restoreUnitsSnapshot = unitsLoader.restore;

function refreshOpenSheet() {
  if (!state.selectedId) return;
  const selected = unitById(state.selectedId);
  if (selected) renderSheet(selected);
}

// AC units only matter on Home (rows) and AC (rows), so poll them only while
// one of those tabs is active rather than every 30s everywhere. The
// initial boot fetch is the caller's `loadUnits()` call. Kept as its own
// gate rather than the shared `createTabPollGate`: it always resets the
// poll to 0 first, then re-arms it only for the two active tabs.
// The AC refresh cadence the README's poll table documents.
const POLL_MS = 30_000;
const scheduleUnits = createPoller(loadUnits);
export function onUnitsTab(tab) {
  scheduleUnits(0);
  if (tab === 'home' || tab === 'ac') {
    loadUnits();
    scheduleUnits(POLL_MS);
  }
  if (tab === 'ac') loadAcPresets();
}

// --------------------------------------------------------------- wire up
// Called once from main.js's boot(), alongside every other domain's
// wire*Controls() function.
export function wireUnitsControls() {
  els.detailBack.addEventListener('click', backToMain);
  els.detail.querySelectorAll('[data-page-to]').forEach(function (link) {
    link.addEventListener('click', function () { openPage(link.dataset.pageTo); });
  });

  els.detailTempDown.addEventListener('click', function () { nudgeSetpoint(state.selectedId, -1); });
  els.detailTempUp.addEventListener('click', function () { nudgeSetpoint(state.selectedId, 1); });
  els.acAllUnits.addEventListener('click', function () { showTab('ac'); });
  els.detailPin.addEventListener('click', function () {
    if (!state.selectedId) return;
    const on = !isToggleOn(els.detailPin);
    setToggleState(els.detailPin, on);
    setPinned(state.selectedId, on);
    renderAcSummary();
  });
  els.detailPower.addEventListener('click', function () {
    const unit = state.selectedId ? unitById(state.selectedId) : null;
    if (unit && canCommand(unit)) applyControl(unit.unit_id, { power: unit.power !== true });
  });
  els.detailFanSelect.addEventListener('change', function () {
    if (state.selectedId) applyControl(state.selectedId, { fan_speed: els.detailFanSelect.value });
  });
  els.detailVaneVertical.addEventListener('change', function () {
    if (state.selectedId) applyControl(state.selectedId, { vane_vertical_direction: els.detailVaneVertical.value });
  });
  els.detailVaneHorizontal.addEventListener('change', function () {
    if (state.selectedId) applyControl(state.selectedId, { vane_horizontal_direction: els.detailVaneHorizontal.value });
  });

  els.detailDisplayName.addEventListener('input', function () { nameDirty = true; });
  els.detailDisplayName.addEventListener('change', function () {
    if (state.selectedId && nameDirty) saveDisplayName(state.selectedId);
  });
  els.detailDisplayName.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') { ev.preventDefault(); els.detailDisplayName.blur(); }
  });

  // The temperature rule saves as it changes: a switch on tap, a number on
  // change (blur), each with its toast.
  wireToggle(els.ruleEnabled, function () { if (state.selectedId) saveRule(state.selectedId); });
  wireToggle(els.ruleBoostEnabled, function () { if (state.selectedId) saveRule(state.selectedId); });
  wireToggle(els.ruleEarlyStartEnabled, function () { if (state.selectedId) saveRule(state.selectedId); });
  [els.ruleCoolTarget, els.ruleHeatTarget, els.ruleWeekendCoolTarget, els.ruleWeekendHeatTarget,
    els.ruleBoostOffset].forEach(function (input) {
    input.addEventListener('input', function () { ruleDirty = true; });
    input.addEventListener('change', function () {
      if (state.selectedId && ruleDirty) saveRule(state.selectedId);
    });
  });

  wireAcSchedules();
  wireAcPresets(loadUnits);
  wireAcDayPlan();
}
