/* One drive's route (#teslaRouteSheet), opened from a drive row in Car history.
 *
 * Reads GET /api/tesla/drives/{start_ts}/route once per open: the drive's
 * points by device, its stops and its speeds, from the local store. The map
 * is an SVG drawn here from those points, with no map tiles and no outside
 * request, so the route never leaves the app.
 *
 * The trails drawn are the phones that were in the car, or the car's own
 * coarse route when none was. Each trail has its own colour and its own dash,
 * so two phones read apart without colour. A phone that sent points but was
 * not aboard is named under the map, not drawn.
 *
 * Lifecycle (data-state on #teslaRouteBody): loading, ready, empty (the
 * drive has fewer than two points), error (the read failed).
 */

'use strict';

import { jsonApi, isAuthRequired } from '../shared/api.js';
import { emptyStateEl } from '../widgets/empty-state.js';
import { fmtClock, plural } from '../shared/format.js';
import { sheet } from '../widgets/sheet.js';

const SVG_NS = 'http://www.w3.org/2000/svg';
const MAP_W = 320;
const MAP_H = 220;
const MAP_PAD = 14;
// One look per trail drawn, in order: a colour token and a dash, so the
// second channel holds without colour. The car's own trail takes the last.
const TRAIL_LOOKS = [
  { color: '--accent', dash: '' },
  { color: '--attention', dash: '7 5' },
];
const CAR_LOOK = { color: '--muted', dash: '2 5' };

const $ = (id) => document.getElementById(id);

let loadSeq = 0;

const routeSheet = sheet($('teslaRouteSheet'), {
  model: 'instant',
  closeButton: $('teslaRouteClose'),
  doneButton: $('teslaRouteDone'),
});

function setState(state) {
  $('teslaRouteBody').dataset.state = state;
}

function showNote(node) {
  $('teslaRouteNote').replaceChildren(node);
  $('teslaRouteNote').hidden = false;
  $('teslaRouteData').hidden = true;
}

function fmtSpeed(kmh) {
  return kmh == null ? null : Math.round(kmh) + ' km/h';
}

function setStat(el, text) {
  el.textContent = text == null ? '—' : text;
}

// Longitude shrinks with latitude: scale it so the route keeps its shape.
function projector(points) {
  const lats = points.map(function (p) { return p[1]; });
  const lons = points.map(function (p) { return p[2]; });
  const midLat = (Math.min(...lats) + Math.max(...lats)) / 2;
  const kx = Math.cos(midLat * Math.PI / 180);
  const minX = Math.min(...lons) * kx;
  const maxX = Math.max(...lons) * kx;
  const minY = Math.min(...lats);
  const maxY = Math.max(...lats);
  const span = Math.max(maxX - minX, maxY - minY, 1e-6);
  const scale = Math.min((MAP_W - 2 * MAP_PAD) / Math.max(maxX - minX, span / 10),
    (MAP_H - 2 * MAP_PAD) / Math.max(maxY - minY, span / 10));
  const offX = (MAP_W - (maxX - minX) * scale) / 2;
  const offY = (MAP_H - (maxY - minY) * scale) / 2;
  return function (lat, lon) {
    return [offX + (lon * kx - minX) * scale, offY + (maxY - lat) * scale];
  };
}

function svgEl(tag, attrs) {
  const el = document.createElementNS(SVG_NS, tag);
  Object.keys(attrs).forEach(function (k) { el.setAttribute(k, attrs[k]); });
  return el;
}

function cssColor(name) {
  return 'var(' + name + ')';
}

function lookFor(trail, index) {
  return trail.device === 'car' ? CAR_LOOK : TRAIL_LOOKS[index % TRAIL_LOOKS.length];
}

function drawMap(shown, stops) {
  const svg = $('teslaRouteMap');
  const all = shown.flatMap(function (t) { return t.points; });
  const at = projector(all);
  const nodes = [];
  shown.forEach(function (trail, i) {
    const look = lookFor(trail, i);
    const line = svgEl('polyline', {
      points: trail.points.map(function (p) { return at(p[1], p[2]).map(function (v) { return v.toFixed(1); }).join(','); }).join(' '),
      fill: 'none',
      'stroke-width': '3',
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round',
      class: 'tesla-route-line',
    });
    line.style.stroke = cssColor(look.color);
    if (look.dash) line.setAttribute('stroke-dasharray', look.dash);
    nodes.push(line);
  });
  const primary = shown.reduce(function (a, b) { return b.points.length > a.points.length ? b : a; });
  const first = at(primary.points[0][1], primary.points[0][2]);
  const last = at(primary.points[primary.points.length - 1][1], primary.points[primary.points.length - 1][2]);
  nodes.push(svgEl('circle', { cx: first[0], cy: first[1], r: 6, class: 'tesla-route-start' }));
  nodes.push(svgEl('rect', { x: last[0] - 6, y: last[1] - 6, width: 12, height: 12, class: 'tesla-route-end' }));
  stops.forEach(function (stop) {
    const p = at(stop.lat, stop.lon);
    nodes.push(svgEl('circle', { cx: p[0], cy: p[1], r: 5, class: 'tesla-route-stop' }));
  });
  svg.replaceChildren(...nodes);
  svg.setAttribute('viewBox', '0 0 ' + MAP_W + ' ' + MAP_H);
}

function legendItem(text, look) {
  const li = document.createElement('li');
  li.className = 'tesla-route-legend-item';
  const swatch = svgEl('svg', { width: 28, height: 10, viewBox: '0 0 28 10', 'aria-hidden': 'true' });
  const line = svgEl('line', { x1: 2, y1: 5, x2: 26, y2: 5, 'stroke-width': 3, 'stroke-linecap': 'round' });
  // A presentation attribute does not resolve var(); the style property does.
  line.style.stroke = cssColor(look.color);
  if (look.dash) line.setAttribute('stroke-dasharray', look.dash);
  swatch.appendChild(line);
  const label = document.createElement('span');
  label.textContent = text;
  li.append(swatch, label);
  return li;
}

function renderLegend(shown, others) {
  const items = shown.map(function (t, i) {
    return legendItem(t.device === 'car' ? 'Car (one point per read)' : t.label, lookFor(t, i));
  });
  $('teslaRouteLegend').replaceChildren(...items);
  const names = others.map(function (t) { return t.label; });
  $('teslaRouteOthers').textContent = names.length
    ? 'Also sent points, not in the car: ' + names.join(', ')
    : '';
  $('teslaRouteOthers').hidden = !names.length;
}

function renderStops(stops) {
  const rows = stops.map(function (stop) {
    const li = document.createElement('li');
    li.className = 'action-row tesla-session-row';
    li.innerHTML =
      '<div class="action-row-main has-avatar">' +
      '  <span class="row-avatar" aria-hidden="true"><svg class="icon" aria-hidden="true"><use href="#i-map-pin"></use></svg></span>' +
      '  <span class="action-row-text">' +
      '    <span class="action-row-title"></span>' +
      '    <span class="action-row-meta"></span>' +
      '  </span>' +
      '</div>';
    li.querySelector('.action-row-title').textContent = stop.place || 'Place unknown';
    const minutes = Math.max(1, Math.round((stop.end_ts - stop.start_ts) / 60));
    li.querySelector('.action-row-meta').textContent =
      fmtClock(stop.start_ts) + ' to ' + fmtClock(stop.end_ts) + ' · ' + plural(minutes, 'minute');
    return li;
  });
  if (!rows.length) {
    const li = document.createElement('li');
    li.className = 'action-row tesla-session-none muted small';
    li.textContent = 'No stops on the way';
    rows.push(li);
  }
  $('teslaRouteStops').replaceChildren(...rows);
}

function render(body) {
  const shown = body.trails.filter(function (t) { return t.shown && t.points.length; });
  const others = body.trails.filter(function (t) { return !t.shown && t.device !== 'car' && t.points.length; });
  if (shown.reduce(function (n, t) { return n + t.points.length; }, 0) < 2) {
    setState('empty');
    showNote(emptyStateEl('map-pin', 'No route was recorded for this drive'));
    return;
  }
  setStat($('teslaRouteTop'), fmtSpeed(body.top_kmh));
  setStat($('teslaRouteAvg'), fmtSpeed(body.avg_kmh));
  setStat($('teslaRouteStopCount'), String(body.stops.length));
  drawMap(shown, body.stops);
  renderLegend(shown, others);
  renderStops(body.stops);
  $('teslaRouteNote').replaceChildren();
  $('teslaRouteNote').hidden = true;
  $('teslaRouteData').hidden = false;
  setState('ready');
}

async function load(drive) {
  const seq = ++loadSeq;
  setState('loading');
  showNote(emptyStateEl('map-pin', 'Reading the route…'));
  let body;
  try {
    body = await jsonApi('/api/tesla/drives/' + encodeURIComponent(drive.start_ts) + '/route');
  } catch (exc) {
    if (seq !== loadSeq || isAuthRequired(exc)) return;
    setState('error');
    showNote(emptyStateEl('triangle-alert', 'The route is unavailable right now', {
      actionLabel: 'Retry', onAction: function () { load(drive); },
    }));
    return;
  }
  if (seq !== loadSeq) return;
  render(body);
}

// `title` is the drive row's own words (its two places), so the sheet and the row agree.
export function openTeslaRoute(drive, title, opener) {
  $('teslaRouteTitle').textContent = title;
  $('teslaRouteWhen').textContent = fmtClock(drive.start_ts) + ' to ' + fmtClock(drive.end_ts) +
    ' · ' + Number(drive.km).toFixed(1) + '\u00a0km';
  routeSheet.open(opener);
  load(drive);
}
