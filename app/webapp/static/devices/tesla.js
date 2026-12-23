/* The car card on the Devices tab (#teslaCard).
 *
 * Reads GET /api/tesla, which serves the sampler's last stored reading and
 * never calls Tesla, so polling here costs no Fleet API request. Read-only:
 * the card has no verb or switch.
 *
 * Visibility and lifecycle (data-state on the card):
 *  - hidden  → not configured, or not known yet (first read pending or
 *              failed), so an install without a car never flashes a card;
 *  - empty   → set up but no stored reading yet (sampler off or no read so
 *              far), said in the empty-state block;
 *  - ready   → battery, range, charging, location and last seen;
 *  - stale   → a refresh failed after a good read: the figures stay and the
 *              head says when they were last updated.
 */

'use strict';

import { jsonApi, isAuthRequired } from '../shared/api.js';
import { emptyStateEl } from '../widgets/empty-state.js';
import { fmtAgo } from '../shared/format.js';
import { createTabPollGate, createViewState, ViewState } from '../shared/view-state.js';

// The store changes at most every 2 min (the sampler's active cadence), so a
// minute keeps "last seen" fresh without busy polling.
const POLL_MS = 60_000;

const view = createViewState(null);
view.set(ViewState.HIDDEN);
let latest = null;

const $ = (id) => document.getElementById(id);

const CHARGING_TITLES = {
  Charging: 'Charging',
  Starting: 'Charging',
  Complete: 'Charge complete',
  Stopped: 'Plugged in',
  NoPower: 'Plugged in',
  Disconnected: 'Not plugged in',
};

const STATE_WORDS = { online: 'Online', asleep: 'Asleep', offline: 'Offline', error: 'Unreachable' };

function chargingText(sample) {
  const state = sample.charging_state;
  const title = CHARGING_TITLES[state] || state || 'Charging state unknown';
  const charging = sample.charging === true;
  const parts = [];
  if (charging && sample.charger_power_kw != null) {
    parts.push(Number(sample.charger_power_kw).toFixed(1) + ' kW');
  }
  if ((charging || state === 'Complete') && sample.charge_energy_added_kwh) {
    parts.push('+' + Number(sample.charge_energy_added_kwh).toFixed(1) + ' kWh added');
  }
  return { title, meta: parts.join(' · ') };
}

function seenText(body) {
  const ts = body.sample && body.sample.ts;
  const ago = ts == null ? null : fmtAgo(ts);
  return { state: STATE_WORDS[body.state] || '', ago: ago ? 'data from ' + ago : '' };
}

// The link for the device's own maps app: Apple Maps on Apple devices, the
// geo: chooser on Android, Google Maps elsewhere.
function mapsUrl(lat, lon) {
  const at = encodeURIComponent(lat) + ',' + encodeURIComponent(lon);
  const agent = navigator.userAgent;
  if (/iPhone|iPad|iPod|Macintosh/.test(agent)) return 'https://maps.apple.com/?ll=' + at + '&q=Car';
  if (/Android/.test(agent)) return 'geo:' + at + '?q=' + at + '(Car)';
  return 'https://www.google.com/maps/search/?api=1&query=' + at;
}

// Setting the href fetches nothing: the position leaves only on a tap.
function renderLocation(location) {
  const link = $('teslaLocation');
  const ago = location ? fmtAgo(location.ts) : null;
  if (location) link.href = mapsUrl(location.lat, location.lon);
  else link.removeAttribute('href');
  $('teslaPlace').textContent = location ? location.place || 'Last position' : 'Not known yet';
  $('teslaPlaceAgo').textContent = ago || '';
  $('teslaPlaceAgo').hidden = !ago;
}

function showEmpty(message) {
  $('teslaEmpty').replaceChildren(emptyStateEl('car', message));
  $('teslaEmpty').hidden = false;
  $('teslaRows').hidden = true;
  $('teslaState').textContent = '';
}

function renderFigures(body) {
  const s = body.sample;
  const pct = s.battery_pct == null ? null : Math.max(0, Math.min(100, Number(s.battery_pct)));
  $('teslaBattery').textContent = pct == null ? '—' : Math.round(pct) + ' %';
  $('teslaRange').textContent = s.range_km == null ? 'Range unknown' : Math.round(s.range_km) + ' km range';
  const meter = $('teslaMeter');
  if (pct == null) meter.removeAttribute('aria-valuenow');
  else meter.setAttribute('aria-valuenow', String(Math.round(pct)));
  $('teslaMeterFill').style.transform = 'scaleX(' + (pct == null ? 0 : pct / 100) + ')';

  const charging = chargingText(s);
  $('teslaCharging').textContent = charging.title;
  $('teslaChargingMeta').textContent = charging.meta;

  renderLocation(body.location);

  // The avatar badge means alive: the car answered awake at the last check.
  const seen = seenText(body);
  $('teslaSeen').textContent = seen.state;
  $('teslaSeenAgo').textContent = seen.ago;
  const avatar = $('teslaSeenAvatar');
  if (body.awake === true) avatar.dataset.badge = 'up';
  else delete avatar.dataset.badge;

  $('teslaEmpty').hidden = true;
  $('teslaRows').hidden = false;
  $('teslaState').textContent = view.state === ViewState.STALE
    ? view.lastUpdatedLabel() + ' · live data unavailable'
    : '';
}

function render() {
  const card = $('teslaCard');
  if (!card) return;
  card.hidden = view.state === ViewState.HIDDEN;
  card.dataset.state = view.state;
  if (view.state === ViewState.EMPTY) {
    showEmpty(latest.sampler_enabled ? 'No car reading yet' : 'Car data collection is off');
  } else if (view.state === ViewState.READY || view.state === ViewState.STALE) {
    renderFigures(latest);
  }
}

export async function loadTesla() {
  try {
    const body = await jsonApi('/api/tesla');
    if (!body || !body.configured) {
      latest = null;
      view.set(ViewState.HIDDEN);
    } else {
      latest = body;
      view.set(body.sample ? ViewState.READY : ViewState.EMPTY, { updatedAt: new Date(), liveUnavailable: false });
    }
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    // Keep what is showing: figures go stale, an empty or hidden card stays.
    if (view.state === ViewState.READY) view.set(ViewState.STALE, { liveUnavailable: true });
  }
  render();
}

export const onTeslaTab = createTabPollGate(loadTesla, 'iot', POLL_MS);
