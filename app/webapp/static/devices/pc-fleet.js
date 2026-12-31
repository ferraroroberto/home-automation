/* PC-fleet UPS-triggered shutdown, in the Devices tab's UPS
 * sheet.
 *
 * Owns the fleet's desired-state shutdown prefs (GET/PUT /api/pc-fleet/prefs)
 * plus a live machine roster read from the hub (GET /api/pc-fleet/machines,
 * polled every ~15s while the Devices tab is open). Each backend PUT sends the whole prefs
 * object — master enable, the runtime-remaining threshold, this PC's
 * `host_action` (shut down | hibernate), and the `excluded`
 * id list (a machine's include-toggle OFF = its id in `excluded`). The hub
 * host row always participates (shut down last over its local path) and has no
 * include toggle. A per-machine Wake button appears only for a down/dormant
 * machine whose `actions.wake` is true, and posts /api/pc-fleet/wake/{id}.
 */

'use strict';

import { bindNumberRow, showNumberRow } from '../_vendored/controls/row-control/number-row.js';
import { els, toast } from '../shared/state.js';
import { jsonApi, isAuthRequired, reportActionFailure } from '../shared/api.js';
import { setToggleState, isToggleOn, wireToggle, buildToggle } from '../widgets/toggle.js';
import { esc } from '../shared/format.js';
import { chipEl } from '../widgets/chip.js';
import { icon } from '../_vendored/shell/icons/icons.js';
import { createPoller } from '../shared/poll.js';

const POLL_MS = 15_000;
const THRESHOLD_MIN = 1;
const THRESHOLD_MAX = 240;

// Module state: the last-known prefs and machine roster. `excluded` is kept
// here (not recomputed from the DOM) so a master-toggle/threshold save while
// the hub is unreachable — no machine rows rendered — never wipes it.
let prefs = { enabled: false, threshold_minutes: 15, excluded: [], host_action: 'shutdown' };
let machines = [];
let hubUnreachable = false;

// Status chip per state, exceptions only: an up machine is the normal
// state and gets no chip. "This host" and an unknown state are neutral facts.
const STATE_LABELS = {
  self: 'This host',
  down: 'Down',
  dormant: 'Dormant',
};
const STATE_TONES = {
  down: 'danger',
  dormant: 'attention',
};

function clampThreshold(value) {
  const n = Math.round(Number(value));
  if (!Number.isFinite(n)) return prefs.threshold_minutes || 15;
  return Math.min(THRESHOLD_MAX, Math.max(THRESHOLD_MIN, n));
}

function renderPrefs() {
  if (els.pcFleetEnabled) setToggleState(els.pcFleetEnabled, prefs.enabled === true);
  if (els.pcFleetThreshold) showNumberRow(els.pcFleetThreshold, prefs.threshold_minutes);
  renderHostAction();
  if (els.pcFleetCaption) {
    els.pcFleetCaption.textContent = 'Trigger when UPS runtime-remaining ≤ ' +
      prefs.threshold_minutes + ' min.';
  }
}

function renderHostAction() {
  (els.pcFleetHostActionBtns || []).forEach(function (btn) {
    btn.setAttribute('aria-pressed', btn.dataset.action === prefs.host_action ? 'true' : 'false');
  });
}

function renderNote() {
  if (!els.pcFleetNote) return;
  if (hubUnreachable) {
    els.pcFleetNote.hidden = false;
    els.pcFleetNote.textContent =
      'Machine list unavailable — the fleet hub is not reachable. Shutdown settings can still be edited.';
  } else {
    els.pcFleetNote.hidden = true;
    els.pcFleetNote.textContent = '';
  }
}

function machineRow(machine) {
  const row = document.createElement('div');
  row.className = 'pc-fleet-machine';
  row.dataset.machineId = machine.id;

  const name = document.createElement('span');
  name.className = 'pc-fleet-machine-name';
  name.textContent = machine.display_name || machine.id;
  row.appendChild(name);

  const rail = document.createElement('div');
  rail.className = 'pc-fleet-machine-rail';

  const rawState = String(machine.state || '');
  if (rawState !== 'up') {
    rail.appendChild(chipEl(
      STATE_LABELS[rawState] || (rawState || 'Unknown'),
      STATE_TONES[rawState] || '',
      'pc-fleet-chip pc-fleet-chip--' + (rawState || 'unknown'),
    ));
  }

  const actions = machine.actions || {};
  if ((rawState === 'down' || rawState === 'dormant') && actions.wake === true) {
    const wake = document.createElement('button');
    wake.type = 'button';
    wake.className = 'icon-button action-row-verb pc-fleet-wake';
    wake.dataset.track = 'pc-fleet.wake';
    wake.dataset.machineId = machine.id;
    wake.title = 'Wake';
    wake.setAttribute('aria-label', 'Wake ' + (machine.display_name || machine.id));
    wake.innerHTML = icon('power');
    rail.appendChild(wake);
  }

  if (machine.is_host === true) {
    const note = document.createElement('span');
    note.className = 'muted small pc-fleet-host-note';
    note.textContent = 'always last · local path';
    rail.appendChild(note);
  } else {
    const included = !(prefs.excluded || []).includes(machine.id);
    const toggle = buildToggle('pc-fleet-include', included, function (next) {
      const set = new Set(prefs.excluded || []);
      if (next) set.delete(machine.id);
      else set.add(machine.id);
      prefs.excluded = Array.from(set);
      savePrefs();
    }, 'pc-fleet.include');
    toggle.setAttribute('aria-label', 'Include ' + (machine.display_name || machine.id) + ' in fleet shutdown');
    rail.appendChild(toggle);
  }

  row.appendChild(rail);
  return row;
}

function renderMachines() {
  if (!els.pcFleetMachines) return;
  els.pcFleetMachines.innerHTML = '';
  machines.forEach(function (machine) {
    els.pcFleetMachines.appendChild(machineRow(machine));
  });
  renderNote();
}

function applyPrefs(payload) {
  if (!payload) return;
  prefs = {
    enabled: payload.enabled === true,
    threshold_minutes: clampThreshold(payload.threshold_minutes),
    excluded: Array.isArray(payload.excluded) ? payload.excluded.slice() : [],
    host_action: payload.host_action === 'hibernate' ? 'hibernate' : 'shutdown',
  };
  renderPrefs();
  renderMachines();
}

async function savePrefs() {
  const payload = {
    enabled: els.pcFleetEnabled ? isToggleOn(els.pcFleetEnabled) : prefs.enabled,
    threshold_minutes: els.pcFleetThreshold
      ? clampThreshold(els.pcFleetThreshold.dataset.saved || els.pcFleetThreshold.value)
      : prefs.threshold_minutes,
    excluded: prefs.excluded || [],
    host_action: prefs.host_action,
  };
  try {
    applyPrefs(await jsonApi('/api/pc-fleet/prefs', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }));
    toast('Fleet shutdown saved', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Fleet shutdown save failed');
  }
}

async function loadMachines() {
  if (!els.pcFleetMachines) return;
  try {
    const body = await jsonApi('/api/pc-fleet/machines');
    machines = (body && Array.isArray(body.machines)) ? body.machines : [];
    hubUnreachable = false;
    renderMachines();
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    machines = [];
    hubUnreachable = true;
    renderMachines();
  }
}

export async function loadPcFleet() {
  if (!els.pcFleetEnabled) return;
  try {
    applyPrefs(await jsonApi('/api/pc-fleet/prefs'));
  } catch (exc) {
    reportActionFailure(exc, 'Fleet shutdown settings failed');
  }
  await loadMachines();
}

async function wakeMachine(id) {
  toast('Waking machine…', 'pending');
  try {
    await jsonApi('/api/pc-fleet/wake/' + encodeURIComponent(id), { method: 'POST' });
    toast('Wake signal sent', 'success');
    loadMachines();
  } catch (exc) {
    reportActionFailure(exc, 'Wake failed');
  }
}

export function wirePcFleet() {
  wireToggle(els.pcFleetEnabled, savePrefs);
  if (els.pcFleetThreshold) {
    bindNumberRow(els.pcFleetThreshold, savePrefs);
  }
  (els.pcFleetHostActionBtns || []).forEach(function (btn) {
    btn.addEventListener('click', function () {
      if (btn.dataset.action === prefs.host_action) return;
      prefs.host_action = btn.dataset.action;
      renderHostAction();
      savePrefs();
    });
  });
  // Wake buttons are re-rendered on every machine refresh — delegate off the
  // stable container so a single listener survives re-renders. (Include
  // toggles carry their own handler via buildToggle.)
  if (els.pcFleetMachines) {
    els.pcFleetMachines.addEventListener('click', function (ev) {
      const btn = ev.target.closest('.pc-fleet-wake');
      if (!btn) return;
      wakeMachine(btn.dataset.machineId);
    });
  }
}

const schedule = createPoller(loadMachines);

export function onPcFleetTab(tab) {
  if (tab === 'iot') {
    loadPcFleet();
    schedule(POLL_MS);
  } else {
    schedule(0);
  }
}
