/* AC day plan — one day of a preset, room by room, read-only (#acDayPlanDialog).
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
 * Lifecycle (data-state on #acDayPlanRows): loading, ready, empty (no preset
 * saved), error (the plan could not be read).
 */

'use strict';

import { jsonApi, isAuthRequired } from '../api.js';
import { emptyStateEl } from '../empty-state.js';
import { friendlyError, localIsoDate } from '../format.js';
import { sheet } from '../sheet.js';
import { state } from '../state.js';
import { ViewState } from '../view-state.js';
import { modeLabel } from './unit-format.js';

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

const $ = (id) => document.getElementById(id);

let data = null;
let width = 0;
let loadSeq = 0;
let hoverMinute = null;
const choice = { preset: null, compare: '', date: null };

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
  data.plans.forEach(function (plan) {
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
    return data.plans.map(function (plan) {
      const segments = plan.units[unitId] || [];
      const planned = segments.some(function (s) { return s.power != null; });
      return planned ? 'On ' + onHours(segments) + ' h' : 'No plan';
    }).join(' / ');
  }
  const words = data.plans.map(function (plan) {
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
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', name.textContent + ': the plan across the day');
  const stripsH = data.plans.length * (STRIP_H + STRIP_GAP);
  const bottom = ROW_H - stripsH - 4;
  const y = yScale(scale, 6, bottom);
  drawGrid(svg, 2, bottom, scale, y);

  const main = data.plans[0].units[unit.unit_id] || [];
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
  data.plans.forEach(function (plan, p) {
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
  words.textContent = data.plans.map(function (plan) {
    const line = changesLine(plan.units[unit.unit_id] || []);
    return data.plans.length > 1 ? plan.name + ': ' + line : line;
  }).join('\n');
  row.append(head, svg, words);
  return row;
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
  const items = [['dp-key-aim', data.plans[0].name]];
  if (data.plans[1]) items.push(['dp-key-aim-b', data.plans[1].name]);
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
}

// Only the head lines and the cursor move with the pointer; the marks stay.
function moveCursor(minute) {
  hoverMinute = minute;
  const cursor = cursorEl();
  cursor.hidden = minute == null;
  if (minute != null) cursor.style.left = padLeft() + xOf(minute) + 'px';
  $('acDayPlanTime').textContent = minute == null ? '' : clock(minute);
  $('acDayPlanRows').querySelectorAll('.dp-row').forEach(function (row) {
    const value = row.querySelector('.dp-row-value');
    if (row.dataset.unitId) {
      value.textContent = rowValue(row.dataset.unitId);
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
  const page = sheet(dialog, { model: 'instant', closeButton: $('acDayPlanClose') });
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
    if (!svg || !data || rowsEl.dataset.state !== ViewState.READY) return;
    moveCursor(minuteAt(ev.clientX, svg));
  }
  // A tap on a phone places the cursor; a sideways drag moves it.
  rowsEl.addEventListener('pointerdown', follow);
  rowsEl.addEventListener('pointermove', follow);
  rowsEl.addEventListener('pointerleave', function () { if (data) moveCursor(null); });
  new ResizeObserver(function () {
    if (dialog.open && data && rowsEl.dataset.state === ViewState.READY &&
        contentWidth() !== width) render();
  }).observe(rowsEl);
}
