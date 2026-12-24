/* The car's history sheet (#teslaHistorySheet), opened from the Car card.
 *
 * Reads GET /api/tesla/history (per-week or per-month figures) and
 * GET /api/tesla/sessions (the latest drives and charging sessions); Day reads
 * the first alone, with period=day and a date, which carries that day's own
 * drives and charging. All serve the local store and never call Tesla, so
 * opening the sheet costs no Fleet API request. Read once per open and per
 * period or day change, never polled: the store gains a session at most every
 * few minutes.
 *
 * The charts show a fixed window of the last WINDOW periods ending at the
 * current one, a period with no activity as an empty bar, so a gap in use
 * reads as a gap instead of the neighbouring bars closing up. Day has no
 * chart: its breakdown is the list of drives and charges.
 *
 * A drive row adds its route's summary (stops, top and average speed, who
 * recorded it) where one was recorded, and then the whole row opens the
 * route sheet (tesla-route.js); the chevron says so.
 *
 * Lifecycle (data-state on #teslaHistoryBody): loading, ready, empty (no
 * drive or charging session stored yet or on the day shown, or collection
 * off), stale (a re-read
 * failed after a good one: the figures stay, labelled), error (no good read).
 */

'use strict';

import { jsonApi, isAuthRequired } from '../shared/api.js';
import { emptyStateEl } from '../widgets/empty-state.js';
import { fmtClock, localIsoDate, plural } from '../shared/format.js';
import { sheet } from '../widgets/sheet.js';
import { openTeslaRoute } from './tesla-route.js';
import {
  createTeslaChargeChart,
  createTeslaKmChart,
  loadChartJs,
  restyleTeslaCharts,
  setTeslaHistoryData,
} from '../energy/charts.js';

// Twelve bars fit a phone-width chart and cover a quarter of weeks or a year
// of months.
const WINDOW = 12;
const SESSION_LIMIT = 5;

const $ = (id) => document.getElementById(id);

let period = 'week';
let day = startOfToday();  // the day the Day view shows, local midnight
let kmChart = null;
let chargeChart = null;
let lastGood = null;  // {history, sessions, view, at}
let loadSeq = 0;

const historySheet = sheet($('teslaHistorySheet'), {
  model: 'instant',
  closeButton: $('teslaHistoryClose'),
  doneButton: $('teslaHistoryDone'),
});

function startOfToday() {
  const now = new Date();
  return new Date(now.getFullYear(), now.getMonth(), now.getDate());
}

function isToday() { return localIsoDate(day) === localIsoDate(new Date()); }

// What is on screen: a reading is shown, or kept as stale, only for the view it was read for.
function viewKey() { return period === 'day' ? 'day ' + localIsoDate(day) : period; }

function setState(state) {
  $('teslaHistoryBody').dataset.state = state;
}

function showNote(node) {
  $('teslaHistoryNote').replaceChildren(node);
  $('teslaHistoryNote').hidden = false;
  $('teslaHistoryData').hidden = true;
}

// The window's period starts as local "YYYY-MM-DD", oldest first; the server
// keys its buckets by the same local calendar start (Monday, or the 1st).
function windowStarts() {
  const now = new Date();
  const starts = [];
  if (period === 'week') {
    const monday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - ((now.getDay() + 6) % 7));
    for (let i = WINDOW - 1; i >= 0; i--) {
      starts.push(new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() - 7 * i));
    }
  } else {
    for (let i = WINDOW - 1; i >= 0; i--) starts.push(new Date(now.getFullYear(), now.getMonth() - i, 1));
  }
  return starts;
}

function periodLabel(d) {
  return period === 'week'
    ? d.toLocaleDateString([], { day: 'numeric', month: 'short' })
    : d.toLocaleDateString([], { month: 'short', year: '2-digit' });
}

function windowBuckets(serverBuckets) {
  const byStart = {};
  serverBuckets.forEach(function (b) { byStart[String(b.start).slice(0, 10)] = b; });
  return windowStarts().map(function (d) {
    const b = byStart[localIsoDate(d)] || {};
    return {
      label: periodLabel(d),
      km: b.km || 0,
      charged_kwh: b.charged_kwh || 0,
      charged_home_kwh: b.charged_home_kwh || 0,
      kwh_per_100km: b.kwh_per_100km == null ? null : b.kwh_per_100km,
      drives: b.drives || 0,
      charging_sessions: b.charging_sessions || 0,
    };
  });
}

function fmtTeslaKwh(v) { return Number(v).toFixed(1) + ' kWh'; }

// A figure and its unit; the unit never breaks inside itself.
function setStat(el, value, unit) {
  if (value == null) {
    el.textContent = '—';
    return;
  }
  const unitEl = document.createElement('span');
  unitEl.className = 'tesla-stat-unit';
  unitEl.textContent = unit;
  el.replaceChildren(value + ' ', unitEl);
}

function periodCaption() {
  if (period === 'day') return isToday() ? 'Today so far' : 'All day';
  return (period === 'week' ? 'This week' : 'This month') + ' so far';
}

function renderStats(current) {
  setStat($('teslaStatKm'), String(Math.round(current.km)), 'km');
  setStat($('teslaStatCharged'), current.charged_kwh.toFixed(1), 'kWh');
  setStat($('teslaStatEff'), current.kwh_per_100km == null ? null : current.kwh_per_100km.toFixed(1), 'kWh/100 km');
  const parts = [
    periodCaption(),
    plural(current.drives, 'drive'),
    plural(current.charging_sessions, 'charging session'),
  ];
  if (current.charged_kwh > 0) parts.push(fmtTeslaKwh(current.charged_home_kwh) + ' at home');
  $('teslaStatsCaption').textContent = parts.join(' · ');
}

function fmtDay(d) {
  return d.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' });
}

// The Day view already names the day, so its rows give the time alone.
function fmtWhen(tsSeconds) {
  return (period === 'day' ? '' : fmtDay(new Date(tsSeconds * 1000)) + ', ') + fmtClock(tsSeconds);
}

function placeWords(place, about) {
  if (!place) return 'unknown';
  // "about near X" says the same thing twice.
  return about ? 'about ' + place.replace(/^near /, '') : place;
}

function driveRoute(d) {
  const route = placeWords(d.start_place, d.start_about) + ' to ' + placeWords(d.end_place, d.end_about);
  return route.charAt(0).toUpperCase() + route.slice(1);
}

function pctSpan(a, b) {
  return a == null || b == null ? null : Math.round(a) + ' to ' + Math.round(b) + ' %';
}

const PLACE_WORDS = { home: 'Home', away: 'Away', unknown: 'Place unknown' };

// Both lines wrap (tesla.css), at a separator: a figure keeps its unit.
function sessionRow(title, when, figures, avatar) {
  const li = document.createElement('li');
  li.className = 'action-row tesla-session-row';
  li.innerHTML =
    '<div class="action-row-main has-avatar">' +
    '  <span class="row-avatar" aria-hidden="true"><svg class="icon" aria-hidden="true"><use href="#i-' + avatar + '"></use></svg></span>' +
    '  <span class="action-row-text">' +
    '    <span class="action-row-title"></span>' +
    '    <span class="action-row-meta"></span>' +
    '  </span>' +
    '</div>';
  li.querySelector('.action-row-title').textContent = title;
  li.querySelector('.action-row-meta').textContent = [
    when, ...figures.filter(Boolean).map(function (f) { return f.replaceAll(' ', '\u00a0'); }),
  ].join(' · ');
  return li;
}

// The route's figures for a drive row; none when no route was recorded.
function routeFigures(route) {
  if (!route || !route.has_route) return [];
  return [
    plural(route.stops, 'stop'),
    route.top_kmh == null ? null : 'top ' + Math.round(route.top_kmh) + ' km/h',
    route.avg_kmh == null ? null : 'avg ' + Math.round(route.avg_kmh) + ' km/h',
    route.recorded_by.length ? 'by ' + route.recorded_by.join(' and ') : null,
  ];
}

function driveRow(d) {
  const title = driveRoute(d);
  const li = sessionRow(title, fmtWhen(d.start_ts) + ' to ' + fmtClock(d.end_ts), [
    Number(d.km).toFixed(1) + ' km',
    d.energy_kwh == null ? null : '~' + fmtTeslaKwh(d.energy_kwh),
    pctSpan(d.start_pct, d.end_pct),
    ...routeFigures(d.route),
  ], 'car');
  if (!d.route || !d.route.has_route) return li;
  // The row's one action is its route: the whole row is the button.
  const main = li.querySelector('.action-row-main');
  const button = document.createElement('button');
  button.type = 'button';
  button.className = main.className;
  button.dataset.track = 'devices.tesla-drive-route';
  button.replaceChildren(...main.childNodes);
  button.insertAdjacentHTML('beforeend',
    '<svg class="icon action-row-chevron" aria-hidden="true"><use href="#i-chevron-right"></use></svg>');
  button.addEventListener('click', function () { openTeslaRoute(d, title, button); });
  main.replaceWith(button);
  return li;
}

function noneRow(text) {
  const li = document.createElement('li');
  li.className = 'action-row tesla-session-none muted small';
  li.textContent = text;
  return li;
}

function renderSessions(sessions) {
  const charges = sessions.charging.map(function (c) {
    const kwh = c.kwh_added == null ? 'Energy unknown' : fmtTeslaKwh(c.kwh_added);
    return sessionRow(kwh + ' · ' + (PLACE_WORDS[c.location] || PLACE_WORDS.unknown), fmtWhen(c.start_ts), [
      pctSpan(c.start_pct, c.end_pct),
      c.peak_kw ? 'peak ' + Number(c.peak_kw).toFixed(1) + ' kW' : null,
    ], 'battery-charging');
  });
  const when = period === 'day' ? 'this day' : 'yet';
  $('teslaChargeHead').textContent = period === 'day' ? 'Charging' : 'Recent charging';
  $('teslaDriveHead').textContent = period === 'day' ? 'Drives' : 'Recent drives';
  $('teslaChargeList').replaceChildren(...(charges.length ? charges : [noneRow('No charging sessions ' + when)]));
  const drives = sessions.drives.map(driveRow);
  $('teslaDriveList').replaceChildren(...(drives.length ? drives : [noneRow('No drives ' + when)]));
}

async function renderData(data, stale) {
  const buckets = period === 'day' ? data.history.buckets : windowBuckets(data.history.buckets);
  $('teslaHistoryCharts').hidden = period === 'day';
  renderStats(buckets[buckets.length - 1]);
  renderSessions(data.sessions);
  $('teslaHistoryData').hidden = false;
  if (stale) {
    const at = data.at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    $('teslaHistoryNote').textContent = 'Last updated ' + at + ' · live data unavailable';
    $('teslaHistoryNote').hidden = false;
  } else {
    $('teslaHistoryNote').replaceChildren();
    $('teslaHistoryNote').hidden = true;
  }
  setState(stale ? 'stale' : 'ready');
  if (period === 'day') return;
  // The charts are built once the sheet is open: Chart.js sizes to a visible box.
  await loadChartJs();
  if (!kmChart) kmChart = createTeslaKmChart($('teslaKmChart'));
  if (!chargeChart) chargeChart = createTeslaChargeChart($('teslaChargeChart'));
  setTeslaHistoryData(kmChart, chargeChart, buckets);
}

// The figures and the sessions of the view on screen.
async function readView() {
  if (period === 'day') {
    const history = await jsonApi('/api/tesla/history?period=day&date=' + localIsoDate(day));
    return [history, history];
  }
  return Promise.all([
    jsonApi('/api/tesla/history?period=' + period),
    jsonApi('/api/tesla/sessions?limit=' + SESSION_LIMIT),
  ]);
}

function emptyMessage(history) {
  if (!history.configured) return 'The car is not set up';
  if (!history.sampler_enabled && (period !== 'day' || isToday())) return 'Car data collection is off';
  return period === 'day' ? 'No drives or charging this day' : 'No drives or charging sessions yet';
}

async function loadHistory() {
  const seq = ++loadSeq;
  const view = viewKey();
  if (!lastGood || lastGood.view !== view) {
    setState('loading');
    showNote(emptyStateEl('chart-line', 'Reading car history…'));
  }
  let history;
  let sessions;
  try {
    [history, sessions] = await readView();
  } catch (exc) {
    if (seq !== loadSeq || isAuthRequired(exc)) return;
    if (lastGood && lastGood.view === view) {
      await renderData(lastGood, true);
    } else {
      setState('error');
      showNote(emptyStateEl('triangle-alert', 'Car history is unavailable right now', {
        actionLabel: 'Retry', onAction: loadHistory,
      }));
    }
    return;
  }
  if (seq !== loadSeq) return;  // the view changed while this read was out
  const nothing = !history.buckets.length && !sessions.drives.length && !sessions.charging.length;
  if (!history.configured || nothing) {
    lastGood = null;
    setState('empty');
    showNote(emptyStateEl('car', emptyMessage(history)));
    return;
  }
  lastGood = { history, sessions, view, at: new Date() };
  await renderData(lastGood, false);
}

function renderDayNav() {
  $('teslaDayPicker').hidden = period !== 'day';
  $('teslaDayLabel').textContent = isToday() ? 'Today' : fmtDay(day);
  $('teslaDayNext').disabled = isToday();
}

function stepDay(days) {
  day = new Date(day.getFullYear(), day.getMonth(), day.getDate() + days);
  if (day > startOfToday()) day = startOfToday();
  renderDayNav();
  loadHistory();
}

function setPeriod(next) {
  if (next === period) return;
  period = next;
  renderDayNav();
  $('teslaHistoryPeriod').querySelectorAll('.segmented-item').forEach(function (btn) {
    btn.setAttribute('aria-pressed', String(btn.dataset.period === period));
  });
  loadHistory();
}

export function restyleTeslaHistoryCharts() {
  restyleTeslaCharts(kmChart, chargeChart);
}

export function wireTeslaHistory() {
  const opener = $('teslaHistoryOpen');
  if (!opener) return;
  opener.addEventListener('click', function () {
    day = startOfToday();
    renderDayNav();
    historySheet.open(opener);
    loadHistory();
  });
  $('teslaHistoryPeriod').addEventListener('click', function (ev) {
    const btn = ev.target.closest('.segmented-item');
    if (btn) setPeriod(btn.dataset.period);
  });
  $('teslaDayPrev').addEventListener('click', function () { stepDay(-1); });
  $('teslaDayNext').addEventListener('click', function () { stepDay(1); });
}
