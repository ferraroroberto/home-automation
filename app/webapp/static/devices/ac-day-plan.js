/* AC day plan — one day of a preset, room by room (#acDayPlanDialog).
 *
 * Opened from the Day plan row under Presets on the AC tab. Reads
 * GET /api/hvac/day-plan once per open and per change of preset, comparison or
 * day, never on a poll: the plan changes only when someone edits it.
 *
 * The rows are small multiples on one 24-hour axis and one temperature scale,
 * drawn as inline SVG so every row lines up to the pixel and the marks take
 * their colour from the design tokens through CSS (the theme switch needs no
 * redraw). Each series has a second, non-colour channel: the first preset is a
 * solid line over a filled on-strip, the compared one a dashed line over a
 * thinner strip, the recorded temperature a dotted line, the solar boost a
 * band. Every row also says its switches in words, so nothing rests on the
 * drawing alone.
 *
 * Edit starts a draft of the chosen preset (ac-day-plan-draft.js): the draft
 * is drawn solid over the saved preset, dashed, and each schedule entry that
 * runs that day gets a handle. Sideways moves the entry's time, up or down the
 * temperature it aims for; the server re-plans the draft on release. Save as
 * preset writes it as a new preset; Load hands over to the Presets sheet. The
 * draft never touches the live settings.
 *
 * Lifecycle (data-state on #acDayPlanRows): loading, ready, empty (no preset
 * saved), error (the plan could not be read).
 */

'use strict';

import { jsonApi, isAuthRequired } from '../shared/api.js';
import { emptyStateEl } from '../widgets/empty-state.js';
import { friendlyError, localIsoDate } from '../shared/format.js';
import { sheet } from '../widgets/sheet.js';
import { state } from '../shared/state.js';
import { ViewState } from '../shared/view-state.js';
import { modeLabel } from './unit-format.js';
import { askPresetLoad, loadAcPresets } from './ac-presets.js';
import {
  changeCount, draftBase, endDraft, isDrafting, movePoint, planDraft, saveDraft,
  snapDegrees, snapMinute, startDraft,
} from './ac-day-plan-draft.js';

const ENDPOINT = '/api/hvac/day-plan';
const SVG_NS = 'http://www.w3.org/2000/svg';
const DAY_MIN = 24 * 60;
// The server's window: Open-Meteo's past hours and the coming week.
const LOOKBACK_DAYS = 92;
const AHEAD_DAYS = 7;
const ROW_H = 76;
const OUTDOOR_H = 56;
const AXIS_H = 22;
const GUTTER = 34;   // y labels, left of the plot
const PAD_R = 8;
const STRIP_H = 6;
const STRIP_GAP = 2;
// Below this width the axis shows every 6 hours instead of every 3.
const NARROW_PX = 520;
const AIM_TOP = 6;
// A handle's touch target, larger than its dot so a finger can take it.
const HANDLE_HIT_R = 14;
const HANDLE_DOT_R = 5;
// Movement before a drag picks its axis: a finger is never perfectly still.
const AXIS_LOCK_PX = 6;
const KEY_MINUTES = 5;
const KEY_MINUTES_FAST = 30;
const KEY_DEGREES = 0.5;
const READ_ONLY_HOW = "Read-only. A rule's target is shown while it steers the unit; otherwise the " +
  "schedule's set temperature. The boost band is where the unit may go while there is solar surplus.";
const EDIT_HOW = "Drag a point sideways to move the schedule's time, on every day it runs; up or down " +
  "for its set temperature, or the rule's target while a rule steers. Arrow keys move a focused point.";

const $ = (id) => document.getElementById(id);

let data = null;
let width = 0;
let loadSeq = 0;
let hoverMinute = null;
let draftPlan = null;  // the draft's plan for the day, while editing
let drag = null;
let scaleNow = null;
let editNote = '';
let page = null;
const choice = { preset: null, compare: '', date: null };

// What the rows draw: the draft over the preset it came from while editing,
// else the chosen preset and its comparison.
function viewPlans() {
  if (draftPlan && data && data.plans.length) return [draftPlan, data.plans[0]];
  return data ? data.plans : [];
}

// ------------------------------------------------------------------ dates
function today() {
  return new Date();
}

function fromIso(iso) {
  const parts = iso.split('-').map(Number);
  return new Date(parts[0], parts[1] - 1, parts[2]);
}

function isWeekend(d) {
  return d.getDay() === 0 || d.getDay() === 6;
}

// The next day of the asked kind from today, today included.
function nextOfKind(weekend) {
  const d = today();
  while (isWeekend(d) !== weekend) d.setDate(d.getDate() + 1);
  return localIsoDate(d);
}

function dayLabel(iso) {
  return fromIso(iso).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' });
}

function clock(minute) {
  const m = Math.max(0, Math.min(DAY_MIN, Math.round(minute)));
  return String(Math.floor(m / 60)).padStart(2, '0') + ':' + String(m % 60).padStart(2, '0');
}

function deg(v) {
  return v == null ? '—' : Number(v).toFixed(1) + '°';
}

// ---------------------------------------------------------------- geometry
function plotW() {
  return Math.max(120, width - GUTTER - PAD_R);
}

function xOf(minute) {
  return GUTTER + (minute / DAY_MIN) * plotW();
}

function minuteAt(clientX, svg) {
  const box = svg.getBoundingClientRect();
  return Math.max(0, Math.min(DAY_MIN - 1, ((clientX - box.left - GUTTER) / plotW()) * DAY_MIN));
}

function svgEl(tag, attrs, cls) {
  const node = document.createElementNS(SVG_NS, tag);
  Object.keys(attrs).forEach(function (k) { node.setAttribute(k, attrs[k]); });
  if (cls) node.setAttribute('class', cls);
  return node;
}

// A shared scale for every room: whole degrees around every value drawn, at
// least six degrees tall so a flat day does not read as a dramatic one.
function roomScale() {
  const values = [];
  viewPlans().forEach(function (plan) {
    Object.values(plan.units).forEach(function (segments) {
      segments.forEach(function (s) {
        if (s.aim_c != null) values.push(s.aim_c);
        if (s.boost_c != null) values.push(s.boost_c);
      });
    });
  });
  Object.values(data.expected.rooms || {}).forEach(function (hours) {
    (hours || []).forEach(function (v) { if (v != null) values.push(v); });
  });
  return paddedScale(values, 6);
}

function paddedScale(values, minSpan) {
  if (!values.length) return { lo: 16, hi: 26 };
  let lo = Math.floor(Math.min.apply(null, values) - 0.5);
  let hi = Math.ceil(Math.max.apply(null, values) + 0.5);
  if (hi - lo < minSpan) {
    const grow = minSpan - (hi - lo);
    lo -= Math.floor(grow / 2);
    hi += Math.ceil(grow / 2);
  }
  return { lo: lo, hi: hi };
}

function yScale(scale, top, bottom) {
  return function (v) { return bottom - ((v - scale.lo) / (scale.hi - scale.lo)) * (bottom - top); };
}

function hourTicks() {
  const step = width < NARROW_PX ? 6 : 3;
  const ticks = [];
  for (let h = 0; h <= 24; h += step) ticks.push(h);
  return ticks;
}

function drawGrid(svg, top, bottom, scale, y) {
  hourTicks().forEach(function (h) {
    svg.appendChild(svgEl('line', { x1: xOf(h * 60), x2: xOf(h * 60), y1: top, y2: bottom }, 'dp-grid'));
  });
  [scale.lo, scale.hi].forEach(function (v) {
    svg.appendChild(svgEl('line', { x1: GUTTER, x2: GUTTER + plotW(), y1: y(v), y2: y(v) }, 'dp-grid'));
    const label = svgEl('text', { x: GUTTER - 6, y: y(v) + 4, 'text-anchor': 'end' }, 'dp-tick');
    label.textContent = v + '°';
    svg.appendChild(label);
  });
}

// An hourly series as a polyline through each hour's middle; a missing hour
// breaks the line rather than bridging it.
function hourlyPath(hours, y) {
  let d = '';
  let pen = false;
  (hours || []).forEach(function (v, h) {
    if (v == null) { pen = false; return; }
    d += (pen ? 'L' : 'M') + xOf(h * 60 + 30).toFixed(1) + ',' + y(v).toFixed(1);
    pen = true;
  });
  return d;
}

// The aim while the unit is on, as steps; off stretches leave a gap.
function stepPath(segments, key, y) {
  let d = '';
  let pen = false;
  segments.forEach(function (s) {
    if (!s.power || s[key] == null) { pen = false; return; }
    const yy = y(s[key]).toFixed(1);
    d += (pen ? 'L' + xOf(s.start).toFixed(1) + ',' + yy : 'M' + xOf(s.start).toFixed(1) + ',' + yy) +
      'L' + xOf(s.end).toFixed(1) + ',' + yy;
    pen = true;
  });
  return d;
}

// --------------------------------------------------------------- the rows
function unitName(unit, index) {
  const live = state.units.find(function (u) { return u.unit_id === unit.unit_id; });
  return unit.name || (live && live.name) || 'Unit ' + (index + 1);
}

function segmentAt(segments, minute) {
  return segments.find(function (s) { return minute >= s.start && minute < s.end; }) || null;
}

function stateWords(s) {
  if (!s || s.power == null) return 'No plan';
  if (!s.power) return 'Off';
  const parts = ['On'];
  if (s.mode) parts.push(modeLabel(s.mode));
  if (s.aim_c != null) parts.push('aims ' + deg(s.aim_c));
  if (s.boost_c != null) parts.push('boost ' + deg(s.boost_c));
  return parts.join(' · ');
}

function onHours(segments) {
  const minutes = segments.reduce(function (sum, s) { return sum + (s.power ? s.end - s.start : 0); }, 0);
  return Math.round(minutes / 6) / 10;
}

// The row's head line: the values under the cursor, or the day's summary.
function rowValue(unitId) {
  const recorded = (data.expected.rooms || {})[unitId];
  if (hoverMinute == null) {
    return viewPlans().map(function (plan) {
      const segments = plan.units[unitId] || [];
      const planned = segments.some(function (s) { return s.power != null; });
      return planned ? 'On ' + onHours(segments) + ' h' : 'No plan';
    }).join(' / ');
  }
  const words = viewPlans().map(function (plan) {
    return stateWords(segmentAt(plan.units[unitId] || [], hoverMinute));
  });
  const hour = Math.floor(hoverMinute / 60);
  if (recorded && recorded[hour] != null) words.push('recorded ' + deg(recorded[hour]));
  return words.join(' / ');
}

function changesLine(segments) {
  return segments.map(function (s, i) {
    if (i === 0) return 'From 00:00 ' + stateWords(s).toLowerCase();
    return clock(s.start) + ' ' + stateWords(s).toLowerCase();
  }).join(' · ');
}

function roomRow(unit, index, scale) {
  const row = document.createElement('section');
  row.className = 'dp-row';
  row.dataset.unitId = unit.unit_id;
  const head = document.createElement('div');
  head.className = 'dp-row-head';
  const name = document.createElement('span');
  name.className = 'dp-row-name';
  name.textContent = unitName(unit, index);
  const value = document.createElement('span');
  value.className = 'dp-row-value';
  value.textContent = rowValue(unit.unit_id);
  head.append(name, value);

  const svg = svgEl('svg', { width: width, height: ROW_H, viewBox: '0 0 ' + width + ' ' + ROW_H }, 'dp-chart');
  // While editing the row holds its focusable handles, so it is a group.
  svg.setAttribute('role', draftPlan ? 'group' : 'img');
  svg.setAttribute('aria-label', name.textContent + ': the plan across the day');
  const plans = viewPlans();
  const stripsH = plans.length * (STRIP_H + STRIP_GAP);
  const bottom = ROW_H - stripsH - 4;
  const y = yScale(scale, AIM_TOP, bottom);
  drawGrid(svg, 2, bottom, scale, y);

  const main = plans[0].units[unit.unit_id] || [];
  main.forEach(function (s) {
    if (!s.power || s.aim_c == null || s.boost_c == null) return;
    const top = Math.min(y(s.aim_c), y(s.boost_c));
    svg.appendChild(svgEl('rect', {
      x: xOf(s.start), width: Math.max(1, xOf(s.end) - xOf(s.start)),
      y: top, height: Math.abs(y(s.aim_c) - y(s.boost_c)),
    }, 'dp-boost'));
  });
  const recorded = (data.expected.rooms || {})[unit.unit_id];
  if (recorded) svg.appendChild(svgEl('path', { d: hourlyPath(recorded, y) }, 'dp-recorded'));
  plans.forEach(function (plan, p) {
    const segments = plan.units[unit.unit_id] || [];
    svg.appendChild(svgEl('path', { d: stepPath(segments, 'aim_c', y) }, p === 0 ? 'dp-aim' : 'dp-aim dp-aim-b'));
    const stripY = bottom + 4 + p * (STRIP_H + STRIP_GAP);
    svg.appendChild(svgEl('rect', { x: GUTTER, width: plotW(), y: stripY, height: STRIP_H, rx: 2 }, 'dp-strip-track'));
    segments.forEach(function (s) {
      if (!s.power) return;
      svg.appendChild(svgEl('rect', {
        x: xOf(s.start), width: Math.max(1, xOf(s.end) - xOf(s.start)),
        y: stripY + (p === 0 ? 0 : 1), height: p === 0 ? STRIP_H : STRIP_H - 2, rx: 2,
      }, p === 0 ? 'dp-strip' : 'dp-strip dp-strip-b'));
    });
  });

  const words = document.createElement('p');
  words.className = 'dp-row-changes';
  words.textContent = plans.map(function (plan) {
    const line = changesLine(plan.units[unit.unit_id] || []);
    return plans.length > 1 ? plan.name + ': ' + line : line;
  }).join('\n');
  if (draftPlan) drawHandles(svg, unit, y, bottom + 4 + STRIP_H / 2);
  row.append(head, svg, words);
  return row;
}

// ------------------------------------------------------------ the handles
// A point sits on the aim line where it sets a temperature, else on the
// draft's on-strip: a switch-off, or an entry with nothing to aim for.
function handleAt(point, y, stripMid) {
  const onLine = point.power && point.aim_c != null;
  return { x: xOf(point.minute), y: onLine ? y(point.aim_c) : stripMid, vertical: onLine && !!point.aim_field };
}

function handleLabel(unitName, point) {
  const what = point.power ? 'on' + (point.mode ? ' ' + modeLabel(point.mode) : '') : 'off';
  let words = unitName + ': ' + what + ' at ' + clock(point.minute);
  if (point.power && point.aim_c != null) words += ', ' + deg(point.aim_c);
  return words;
}

function drawHandles(svg, unit, y, stripMid) {
  const name = svg.getAttribute('aria-label').split(':')[0];
  (draftPlan.points[unit.unit_id] || []).forEach(function (point, i) {
    const at = handleAt(point, y, stripMid);
    const g = svgEl('g', { transform: 'translate(' + at.x.toFixed(1) + ',' + at.y.toFixed(1) + ')' },
      'dp-handle' + (point.power ? '' : ' dp-handle-off'));
    g.setAttribute('tabindex', '0');
    g.setAttribute('role', 'button');
    g.setAttribute('aria-roledescription', 'draggable point');
    g.setAttribute('aria-label', handleLabel(name, point));
    g.dataset.unitId = unit.unit_id;
    g.dataset.point = String(i);
    g.dataset.entryId = point.entry_id;
    g.dataset.vertical = String(at.vertical);
    g.append(svgEl('circle', { r: HANDLE_HIT_R }, 'dp-handle-hit'), svgEl('circle', { r: HANDLE_DOT_R }, 'dp-handle-dot'));
    svg.appendChild(g);
  });
}

// The aim lines' lowest pixel in a room row: the strips sit under it.
function aimBottom() {
  return ROW_H - viewPlans().length * (STRIP_H + STRIP_GAP) - 4;
}

function degreesPerPx() {
  return (scaleNow.hi - scaleNow.lo) / (aimBottom() - AIM_TOP);
}

function pointOf(handle) {
  return draftPlan.points[handle.dataset.unitId][Number(handle.dataset.point)];
}

// What the handle would set, as words beside the cursor clock.
function dragWords(point, minute, degrees) {
  let words = clock(snapMinute(minute));
  if (point.power && degrees != null) words += ' · ' + deg(snapDegrees(degrees));
  return words;
}

function startDrag(ev, handle) {
  const point = pointOf(handle);
  drag = {
    handle: handle, point: point, unitId: handle.dataset.unitId,
    x0: ev.clientX, y0: ev.clientY, axis: null,
    minute: point.minute, degrees: point.aim_c,
    vertical: handle.dataset.vertical === 'true',
    transform: handle.getAttribute('transform'),
  };
  handle.setPointerCapture(ev.pointerId);
  handle.classList.add('is-dragging');
  ev.preventDefault();
  ev.stopPropagation();
}

function moveDrag(ev) {
  const dx = ev.clientX - drag.x0;
  const dy = ev.clientY - drag.y0;
  if (!drag.axis) {
    if (Math.max(Math.abs(dx), Math.abs(dy)) < AXIS_LOCK_PX) return;
    drag.axis = Math.abs(dy) > Math.abs(dx) && drag.vertical ? 'y' : 'x';
  }
  const at = drag.transform.match(/translate\(([-\d.]+),([-\d.]+)\)/);
  let x = Number(at[1]);
  let y = Number(at[2]);
  if (drag.axis === 'x') {
    drag.minute = snapMinute(drag.point.minute + (dx / plotW()) * DAY_MIN);
    x = xOf(drag.minute);
  } else {
    drag.degrees = snapDegrees(drag.point.aim_c - dy * degreesPerPx());
    y = y + (drag.point.aim_c - drag.degrees) / degreesPerPx();
  }
  drag.handle.setAttribute('transform', 'translate(' + x.toFixed(1) + ',' + y.toFixed(1) + ')');
  $('acDayPlanTime').textContent = dragWords(drag.point, drag.minute, drag.degrees);
}

async function endDrag(cancelled) {
  const done = drag;
  drag = null;
  done.handle.classList.remove('is-dragging');
  if (cancelled || !done.axis) {
    done.handle.setAttribute('transform', done.transform);
    $('acDayPlanTime').textContent = '';
    return;
  }
  if (done.axis === 'x') movePoint(done.unitId, done.point, done.minute, null);
  else movePoint(done.unitId, done.point, null, done.degrees);
  await replan(done.unitId, done.point.entry_id);
}

function nudgeHandle(ev, handle) {
  const point = pointOf(handle);
  const vertical = handle.dataset.vertical === 'true';
  const step = ev.shiftKey ? KEY_MINUTES_FAST : KEY_MINUTES;
  let minute = null;
  let degrees = null;
  if (ev.key === 'ArrowLeft') minute = point.minute - step;
  else if (ev.key === 'ArrowRight') minute = point.minute + step;
  else if (ev.key === 'ArrowUp' && vertical) degrees = point.aim_c + KEY_DEGREES;
  else if (ev.key === 'ArrowDown' && vertical) degrees = point.aim_c - KEY_DEGREES;
  else return;
  ev.preventDefault();
  movePoint(handle.dataset.unitId, point, minute, degrees);
  replan(handle.dataset.unitId, point.entry_id);
}

// Re-plan the draft and redraw; focus returns to the handle that moved, unless
// the person has moved on while the server answered: taking it back from the
// name field would swallow what they type.
async function replan(unitId, entryId) {
  editNote = '';
  const from = document.activeElement;
  try {
    const planned = await planDraft(choice.date);
    if (!planned) return;
    draftPlan = planned;
  } catch (exc) {
    if (!isAuthRequired(exc)) editNote = 'The draft could not be planned: ' + friendlyError(exc);
  }
  hoverMinute = null;
  const rowsEl = $('acDayPlanRows');
  const held = document.activeElement;
  // Read before render(), which drops the focused handle with its row.
  const free = held === from || held === document.body || rowsEl.contains(held);
  render();
  const again = rowsEl.querySelector(
    '.dp-handle[data-unit-id="' + unitId + '"][data-entry-id="' + entryId + '"]');
  if (again && free) again.focus();
}

// ----------------------------------------------------------- the edit bar
function editNoteWords() {
  if (editNote) return editNote;
  if (!isDrafting()) return '';
  const n = changeCount();
  const of = 'Draft of ' + draftBase().name + ': ';
  return of + (n ? n + ' change' + (n === 1 ? '' : 's') + ', not saved.' : 'no changes yet.');
}

function syncEditBar() {
  const drafting = isDrafting();
  const ready = !!(data && data.plans.length);
  $('acDayPlanEdit').dataset.drafting = String(drafting);
  $('acDayPlanEditStart').hidden = drafting;
  $('acDayPlanEditStart').disabled = !ready;
  $('acDayPlanLoad').hidden = drafting || !ready || choice.preset === data.loaded_id;
  $('acDayPlanDiscard').hidden = !drafting;
  $('acDayPlanSaveRow').hidden = !drafting;
  $('acDayPlanSave').disabled = !drafting || !changeCount();
  $('acDayPlanPreset').disabled = drafting || !(data && data.presets.length);
  $('acDayPlanCompare').disabled = drafting || !(data && data.presets.length >= 2);
  $('acDayPlanEditNote').textContent = editNoteWords();
  $('acDayPlanHow').textContent = drafting ? EDIT_HOW : READ_ONLY_HOW;
}

async function beginEdit() {
  const preset = data && data.plans[0];
  if (!preset) return;
  editNote = '';
  try {
    if (!await startDraft(preset)) return;
    const planned = await planDraft(choice.date);
    if (!isDrafting()) return;
    if (planned) draftPlan = planned;
  } catch (exc) {
    endDraft();
    draftPlan = null;
    if (!isAuthRequired(exc)) editNote = 'The preset could not be read for editing: ' + friendlyError(exc);
    syncEditBar();
    return;
  }
  hoverMinute = null;
  $('acDayPlanSaveName').value = (preset.name + ' edited').slice(0, 40);
  render();
}

function discardEdit() {
  endDraft();
  draftPlan = null;
  editNote = '';
  hoverMinute = null;
  render();
}

async function saveEdit() {
  const name = $('acDayPlanSaveName').value.trim();
  if (!name) {
    editNote = 'Give the new preset a name.';
    syncEditBar();
    $('acDayPlanSaveName').focus();
    return;
  }
  $('acDayPlanSave').disabled = true;
  let id;
  try {
    id = await saveDraft(name);
  } catch (exc) {
    if (!isAuthRequired(exc)) {
      editNote = 'Not saved: ' + friendlyError(exc, 'the name is taken, or the draft holds something not accepted');
    }
    syncEditBar();
    return;
  }
  endDraft();
  draftPlan = null;
  editNote = 'Saved as ' + name + '. Nothing changes in the house until it is loaded.';
  if (id) choice.preset = id;
  choice.compare = '';
  loadAcPresets();
  await load();
}

function handOverLoad() {
  const id = choice.preset;
  page.close();
  askPresetLoad(id);
}

function outdoorRow() {
  const row = document.createElement('section');
  row.className = 'dp-row dp-row-outdoor';
  const head = document.createElement('div');
  head.className = 'dp-row-head';
  const name = document.createElement('span');
  name.className = 'dp-row-name';
  name.textContent = 'Outdoor';
  const value = document.createElement('span');
  value.className = 'dp-row-value';
  head.append(name, value);
  const out = data.outdoor;
  if (!out.available) {
    value.textContent = 'Unavailable';
    row.append(head);
    return row;
  }
  const hours = out.hourly;
  if (hoverMinute != null) {
    value.textContent = deg(hours[Math.floor(hoverMinute / 60)]);
  } else {
    value.textContent = (out.forecast ? 'Forecast' : 'Recorded') + ' · mean ' + deg(out.mean_c);
  }
  const scale = paddedScale(hours.filter(function (v) { return v != null; }), 4);
  const svg = svgEl('svg', { width: width, height: OUTDOOR_H, viewBox: '0 0 ' + width + ' ' + OUTDOOR_H }, 'dp-chart');
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', 'Outdoor temperature across the day');
  const y = yScale(scale, 6, OUTDOOR_H - 4);
  drawGrid(svg, 2, OUTDOOR_H - 4, scale, y);
  const line = hourlyPath(hours, y);
  if (line) {
    const first = hours.findIndex(function (v) { return v != null; });
    let last = hours.length - 1;
    while (last > 0 && hours[last] == null) last--;
    const area = line + 'L' + xOf(last * 60 + 30).toFixed(1) + ',' + (OUTDOOR_H - 4) +
      'L' + xOf(first * 60 + 30).toFixed(1) + ',' + (OUTDOOR_H - 4) + 'Z';
    svg.appendChild(svgEl('path', { d: area }, 'dp-outdoor-area'));
    svg.appendChild(svgEl('path', { d: line }, 'dp-outdoor'));
  }
  row.append(head, svg);
  return row;
}

function axisRow() {
  const svg = svgEl('svg', { width: width, height: AXIS_H, viewBox: '0 0 ' + width + ' ' + AXIS_H }, 'dp-chart dp-axis');
  svg.setAttribute('aria-hidden', 'true');
  hourTicks().forEach(function (h) {
    const anchor = h === 0 ? 'start' : (h === 24 ? 'end' : 'middle');
    const label = svgEl('text', { x: xOf(h * 60), y: 15, 'text-anchor': anchor }, 'dp-tick');
    label.textContent = String(h).padStart(2, '0') + ':00';
    svg.appendChild(label);
  });
  return svg;
}

function legend() {
  const plans = viewPlans();
  const items = [['dp-key-aim', plans[0].name]];
  if (plans[1]) items.push(['dp-key-aim-b', plans[1].name + (draftPlan ? ' (saved)' : '')]);
  items.push(['dp-key-boost', 'Solar boost'], ['dp-key-recorded', 'Recorded'], ['dp-key-strip', 'On']);
  $('acDayPlanLegend').replaceChildren.apply($('acDayPlanLegend'), items.map(function (item) {
    const span = document.createElement('span');
    span.className = 'dp-key ' + item[0];
    span.textContent = item[1];
    return span;
  }));
}

function sourceLine() {
  const ex = data.expected;
  if (!ex.date) return 'No comparable day has been recorded yet, so no expected line is drawn.';
  let line = 'Expected room temperature: recorded on ' + dayLabel(ex.date);
  if (ex.outdoor_mean_c != null) line += ', outdoor mean ' + deg(ex.outdoor_mean_c);
  line += '. It is what the rooms did that day, not a prediction for this preset.';
  return line;
}

// The rows' own side padding: the charts fill the box inside it, and the
// cursor, placed against the padding box, is shifted by it.
function padLeft() {
  return parseFloat(getComputedStyle($('acDayPlanRows')).paddingLeft) || 0;
}

function contentWidth() {
  const rowsEl = $('acDayPlanRows');
  const style = getComputedStyle(rowsEl);
  return Math.round(rowsEl.clientWidth - (parseFloat(style.paddingLeft) || 0) - (parseFloat(style.paddingRight) || 0));
}

function cursorEl() {
  let cursor = $('acDayPlanRows').querySelector('.dp-cursor');
  if (!cursor) {
    cursor = document.createElement('div');
    cursor.className = 'dp-cursor';
    cursor.setAttribute('aria-hidden', 'true');
  }
  return cursor;
}

function render() {
  const rowsEl = $('acDayPlanRows');
  if (!data || !data.plans.length) return;
  width = contentWidth() || width || 320;
  const scale = roomScale();
  scaleNow = scale;
  const rows = [outdoorRow(), axisRow()];
  data.units.forEach(function (unit, i) { rows.push(roomRow(unit, i, scale)); });
  const cursor = cursorEl();
  cursor.hidden = hoverMinute == null;
  if (hoverMinute != null) cursor.style.left = padLeft() + xOf(hoverMinute) + 'px';
  rows.push(cursor);
  rowsEl.replaceChildren.apply(rowsEl, rows);
  legend();
  $('acDayPlanSource').textContent = sourceLine();
  $('acDayPlanTime').textContent = hoverMinute == null ? '' : clock(hoverMinute);
  syncEditBar();
}

// Only the head lines and the cursor move with the pointer; the marks stay.
// While editing, the rooms' head lines keep their summary: a line that wraps
// differently would shift the handles under the pointer.
function moveCursor(minute) {
  hoverMinute = minute;
  const cursor = cursorEl();
  cursor.hidden = minute == null;
  if (minute != null) cursor.style.left = padLeft() + xOf(minute) + 'px';
  $('acDayPlanTime').textContent = minute == null ? '' : clock(minute);
  $('acDayPlanRows').querySelectorAll('.dp-row').forEach(function (row) {
    const value = row.querySelector('.dp-row-value');
    if (row.dataset.unitId) {
      if (!draftPlan) value.textContent = rowValue(row.dataset.unitId);
    } else if (data.outdoor.available) {
      value.textContent = minute == null
        ? (data.outdoor.forecast ? 'Forecast' : 'Recorded') + ' · mean ' + deg(data.outdoor.mean_c)
        : deg(data.outdoor.hourly[Math.floor(minute / 60)]);
    }
  });
}

// ------------------------------------------------------------ the controls
function fillPickers() {
  const presets = data ? data.presets : [];
  [['acDayPlanPreset', false], ['acDayPlanCompare', true]].forEach(function (pair) {
    const select = $(pair[0]);
    const options = pair[1] ? [{ id: '', name: 'Nothing' }].concat(presets) : presets;
    select.replaceChildren.apply(select, options.map(function (p) {
      const option = document.createElement('option');
      option.value = p.id;
      option.textContent = p.name + (data && p.id === data.loaded_id ? ' (loaded)' : '');
      return option;
    }));
  });
  $('acDayPlanPreset').value = choice.preset || '';
  $('acDayPlanCompare').value = choice.compare || '';
  $('acDayPlanPreset').disabled = !presets.length;
  $('acDayPlanCompare').disabled = presets.length < 2;
}

function syncDayControls() {
  const weekend = isWeekend(fromIso(choice.date));
  $('acDayPlanKind').querySelectorAll('.segmented-item').forEach(function (button) {
    button.setAttribute('aria-pressed', String((button.dataset.kind === 'weekend') === weekend));
  });
  $('acDayPlanDate').value = choice.date;
}

function setState(name, node) {
  const rowsEl = $('acDayPlanRows');
  rowsEl.dataset.state = name;
  if (node) rowsEl.replaceChildren(node);
}

async function load() {
  const seq = ++loadSeq;
  if (!data) setState(ViewState.LOADING, emptyStateEl('chart-line', 'Reading the day plan…'));
  const params = new URLSearchParams({ date: choice.date });
  if (choice.preset) params.set('preset', choice.preset);
  if (choice.compare) params.set('compare', choice.compare);
  let reply;
  try {
    reply = await jsonApi(ENDPOINT + '?' + params.toString());
  } catch (exc) {
    if (seq !== loadSeq || isAuthRequired(exc)) return;
    data = null;
    setState(ViewState.ERROR, emptyStateEl('triangle-alert',
      'The day plan could not be read: ' + friendlyError(exc), { actionLabel: 'Retry', onAction: load }));
    $('acDayPlanSource').textContent = '';
    $('acDayPlanLegend').replaceChildren();
    return;
  }
  if (seq !== loadSeq) return;
  data = reply;
  if (!data.plans.length) {
    fillPickers();
    setState(ViewState.EMPTY, emptyStateEl('sliders-horizontal', 'No preset saved yet. Save one under Presets first.'));
    $('acDayPlanSource').textContent = '';
    $('acDayPlanLegend').replaceChildren();
    return;
  }
  choice.preset = data.plans[0].id;
  if (!data.plans[1]) choice.compare = '';
  if (isDrafting()) {
    try {
      const planned = await planDraft(choice.date);
      if (planned) draftPlan = planned;
    } catch (exc) {
      if (seq !== loadSeq) return;
      if (!isAuthRequired(exc)) editNote = 'The draft could not be planned: ' + friendlyError(exc);
    }
    if (seq !== loadSeq) return;
  }
  fillPickers();
  $('acDayPlanRows').dataset.state = ViewState.READY;
  render();
}

function setDate(iso) {
  choice.date = iso;
  syncDayControls();
  load();
}

export function wireAcDayPlan() {
  const dialog = $('acDayPlanDialog');
  if (!dialog) return;
  // Closing drops the draft: it was never saved, and nothing else holds it.
  page = sheet(dialog, { model: 'instant', closeButton: $('acDayPlanClose'), onClose: function () {
    endDraft();
    draftPlan = null;
    editNote = '';
  } });
  $('acDayPlanRow').addEventListener('click', function () {
    choice.preset = null;
    choice.compare = '';
    const now = today();
    const earliest = new Date(now.getFullYear(), now.getMonth(), now.getDate() - LOOKBACK_DAYS);
    const latest = new Date(now.getFullYear(), now.getMonth(), now.getDate() + AHEAD_DAYS);
    $('acDayPlanDate').min = localIsoDate(earliest);
    $('acDayPlanDate').max = localIsoDate(latest);
    hoverMinute = null;
    data = null;
    page.open($('acDayPlanRow'));
    setDate(localIsoDate(now));
  });
  $('acDayPlanPreset').addEventListener('change', function () {
    editNote = '';
    choice.preset = $('acDayPlanPreset').value;
    if (choice.compare === choice.preset) choice.compare = '';
    load();
  });
  $('acDayPlanCompare').addEventListener('change', function () {
    choice.compare = $('acDayPlanCompare').value;
    load();
  });
  $('acDayPlanKind').addEventListener('click', function (ev) {
    const button = ev.target.closest('.segmented-item');
    if (button) setDate(nextOfKind(button.dataset.kind === 'weekend'));
  });
  $('acDayPlanDate').addEventListener('change', function () {
    const value = $('acDayPlanDate').value;
    if (value && value >= $('acDayPlanDate').min && value <= $('acDayPlanDate').max) setDate(value);
    else syncDayControls();
  });
  const rowsEl = $('acDayPlanRows');
  function follow(ev) {
    const svg = ev.target.closest && ev.target.closest('svg.dp-chart');
    if (drag || !svg || !data || rowsEl.dataset.state !== ViewState.READY) return;
    moveCursor(minuteAt(ev.clientX, svg));
  }
  // A handle takes the pointer for itself; elsewhere a tap on a phone places
  // the cursor and a sideways drag moves it.
  rowsEl.addEventListener('pointerdown', function (ev) {
    const handle = ev.target.closest && ev.target.closest('.dp-handle');
    if (handle && draftPlan) startDrag(ev, handle);
    else follow(ev);
  });
  rowsEl.addEventListener('pointermove', function (ev) { if (drag) moveDrag(ev); });
  rowsEl.addEventListener('pointerup', function () { if (drag) endDrag(false); });
  rowsEl.addEventListener('pointercancel', function () { if (drag) endDrag(true); });
  rowsEl.addEventListener('keydown', function (ev) {
    const handle = ev.target.closest && ev.target.closest('.dp-handle');
    if (handle && draftPlan) nudgeHandle(ev, handle);
  });
  $('acDayPlanEditStart').addEventListener('click', beginEdit);
  $('acDayPlanDiscard').addEventListener('click', discardEdit);
  $('acDayPlanSave').addEventListener('click', saveEdit);
  $('acDayPlanSaveName').addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') { ev.preventDefault(); saveEdit(); }
  });
  $('acDayPlanLoad').addEventListener('click', handOverLoad);
  rowsEl.addEventListener('pointermove', follow);
  rowsEl.addEventListener('pointerleave', function () { if (data && !drag) moveCursor(null); });
  new ResizeObserver(function () {
    if (dialog.open && data && rowsEl.dataset.state === ViewState.READY &&
        contentWidth() !== width) render();
  }).observe(rowsEl);
}
