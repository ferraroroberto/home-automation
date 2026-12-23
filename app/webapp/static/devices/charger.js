/* The home charger: the Charger card and its control sheet on Devices, and the
 * Charger meter card on Energy.
 *
 * All three show GET /api/charger, whose reading is at most a minute old. The
 * server answers `reading: null` when the charger did not answer; every figure
 * then reads as a dash and the state as Unknown, never as idle or 0 W. A
 * request that fails here is treated the same way.
 *
 * The sheet's controls each send one POST /api/charger/control. The server
 * answers only once the charger has confirmed the setting, so what the sheet
 * shows afterwards is the charger's own state, and a refused or unconfirmed
 * command goes back to it. The current is sent once the stepper settles.
 *
 * The Energy card shows the charger's own meter clamp as a second opinion on
 * the inverter's figures. It is never added to them.
 */

'use strict';

import { jsonApi, isAuthRequired, reportActionFailure } from '../shared/api.js';
import { fmtW, trimNum } from '../shared/format.js';
import { sheet } from '../widgets/sheet.js';
import { toast } from '../shared/state.js';
import { setToggleState, wireToggle } from '../widgets/toggle.js';
import { createTabPollGate, createViewState, ViewState } from '../shared/view-state.js';

const POLL_MS = 60_000;
// The stepper waits this long after the last tap, so dialling from 6 to 16 A is one command.
const CURRENT_SETTLE_MS = 900;
// The server waits for the charger's own read-back before it answers.
const CONTROL_TIMEOUT_MS = 60_000;

const view = createViewState(null);
view.set(ViewState.HIDDEN);
let reading = null;      // null: the charger did not answer
let sending = false;
let pendingCurrent = null;
let currentTimer = null;
let controlSheet = null;

const $ = (id) => document.getElementById(id);

function setText(id, text) {
  $(id).textContent = text;
}

function fmtAmps(value) {
  return value == null ? '—' : trimNum(Number(value).toFixed(1)) + ' A';
}

function fmtDuration(seconds) {
  if (seconds == null) return '—';
  const minutes = Math.floor(seconds / 60);
  return minutes < 60 ? minutes + ' min' : Math.floor(minutes / 60) + ' h ' + (minutes % 60) + ' min';
}

function stateText(r) {
  if (!r) return 'Unknown';
  if (r.fault) return 'Charger fault';
  if (r.charging) return 'Charging';
  if (r.plugged_in == null) return 'Unknown';
  if (!r.plugged_in) return 'Not plugged in';
  return r.paused ? 'Paused' : 'Plugged in, not charging';
}

function modeText(r) {
  if (!r) return 'The charger is not answering';
  const parts = [];
  if (r.locked) parts.push('Locked');
  if (r.paused && !r.plugged_in) parts.push('Paused');
  if (r.dynamic != null) parts.push('Dynamic mode ' + (r.dynamic ? 'on' : 'off'));
  if (r.set_current_a != null) parts.push('set to ' + r.set_current_a + ' A');
  return parts.join(' · ');
}

function phasesText(r) {
  const phases = r ? [r.current_l1_a, r.current_l2_a, r.current_l3_a] : [null, null, null];
  return phases.map(function (amps, i) { return 'L' + (i + 1) + ' ' + fmtAmps(amps); }).join(' · ');
}

function gridText(watts) {
  if (watts == null) return { name: 'Grid', value: '—' };
  if (Math.round(watts) === 0) return { name: 'Grid', value: '0 W' };
  return { name: watts > 0 ? 'Grid, importing' : 'Grid, exporting', value: fmtW(Math.abs(watts)) };
}

function renderCard() {
  const r = reading;
  setText('chargerState', stateText(r));
  setText('chargerMode', modeText(r));
  setText('chargerPower', fmtW(r && r.power_w));
  setText('chargerTime', r ? fmtDuration(r.charge_time_s) : '—');
  setText('chargerEnergy', r && r.session_kwh != null ? Number(r.session_kwh).toFixed(1) + ' kWh' : '—');
  setText('chargerPhases', phasesText(r));
  $('chargerAvatar').dataset.badge = r ? 'up' : 'down';
}

function renderMeter() {
  const grid = gridText(reading && reading.grid_w);
  setText('chargerMeterHome', fmtW(reading && reading.house_w));
  setText('chargerMeterSolar', fmtW(reading && reading.solar_w));
  setText('chargerMeterGridName', grid.name);
  setText('chargerMeterGrid', grid.value);
  setText('chargerMeterState', reading ? '' : 'Charger not answering');
}

function renderSheet() {
  const r = reading;
  const offline = !r;
  $('chargerSheetOffline').hidden = !offline;
  setText('chargerSheetState', stateText(r));
  const pause = $('chargerPause');
  pause.textContent = r && r.paused ? 'Start' : 'Pause';
  pause.disabled = offline || sending || r.paused == null;
  setToggleState($('chargerDynamic'), !!(r && r.dynamic));
  $('chargerDynamic').disabled = offline || sending || r.dynamic == null;
  const amps = pendingCurrent != null ? pendingCurrent : r && r.set_current_a;
  setText('chargerCurrent', amps == null ? '—' : amps + ' A');
  const locked = offline || sending || amps == null;
  $('chargerCurrentDown').disabled = locked || amps <= r.min_current_a;
  $('chargerCurrentUp').disabled = locked || amps >= r.max_current_a;
  setText('chargerCurrentRange', r ? r.min_current_a + ' to ' + r.max_current_a + ' A' : '');
}

function render() {
  const hidden = view.state === ViewState.HIDDEN;
  $('chargerCard').hidden = hidden;
  $('chargerCard').dataset.state = view.state;
  $('chargerMeterCard').hidden = hidden;
  if (hidden) return;
  renderCard();
  renderMeter();
  renderSheet();
}

function show(body) {
  reading = body.reading;
  view.set(!body.configured ? ViewState.HIDDEN : reading ? ViewState.READY : ViewState.ERROR);
  render();
}

export async function loadCharger() {
  if (sending) return;  // the command's own answer is newer than this read
  try {
    const body = await jsonApi('/api/charger');
    if (!sending) show(body || { configured: false, reading: null });
  } catch (exc) {
    if (isAuthRequired(exc) || sending) return;
    // An install that never showed a charger stays without the card.
    if (view.state !== ViewState.HIDDEN) show({ configured: true, reading: null });
  }
}

async function send(patch, done) {
  sending = true;
  render();
  toast('Sending…', 'pending');
  let failed = false;
  try {
    const body = await jsonApi('/api/charger/control', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
      timeoutMs: CONTROL_TIMEOUT_MS,
    });
    reading = body.reading;
    toast(done, 'success');
  } catch (exc) {
    failed = true;
    reportActionFailure(exc, 'Charger not changed');
  }
  sending = false;
  // A current dialled while another command was out still has to go.
  if (failed || patch.current_a != null) pendingCurrent = null;
  render();
  if (failed) await loadCharger();
  else flushCurrent();
}

function flushCurrent() {
  clearTimeout(currentTimer);
  currentTimer = null;
  if (pendingCurrent == null || sending) return;
  if (!reading || pendingCurrent === reading.set_current_a) {
    pendingCurrent = null;
    render();
    return;
  }
  send({ current_a: pendingCurrent }, 'Current set to ' + pendingCurrent + ' A');
}

function nudgeCurrent(step) {
  if (!reading || sending) return;
  const from = pendingCurrent != null ? pendingCurrent : reading.set_current_a;
  if (from == null) return;
  pendingCurrent = Math.max(reading.min_current_a, Math.min(reading.max_current_a, from + step));
  renderSheet();
  clearTimeout(currentTimer);
  currentTimer = setTimeout(flushCurrent, CURRENT_SETTLE_MS);
}

export const onChargerTab = createTabPollGate(loadCharger, ['iot', 'energy'], POLL_MS);

export function wireCharger() {
  controlSheet = sheet($('chargerSheet'), {
    model: 'instant',
    closeButton: $('chargerSheetClose'),
    doneButton: $('chargerSheetDone'),
    onClose: flushCurrent,
  });
  $('chargerOpen').addEventListener('click', function () {
    renderSheet();
    controlSheet.open($('chargerOpen'));
  });
  $('chargerPause').addEventListener('click', function () {
    if (!reading) return;
    const paused = !reading.paused;
    send({ paused: paused }, paused ? 'Charging paused' : 'Charging can start');
  });
  wireToggle($('chargerDynamic'), function (on) {
    send({ dynamic: on }, 'Dynamic mode ' + (on ? 'on' : 'off'));
  });
  $('chargerCurrentDown').addEventListener('click', function () { nudgeCurrent(-1); });
  $('chargerCurrentUp').addEventListener('click', function () { nudgeCurrent(1); });
}
