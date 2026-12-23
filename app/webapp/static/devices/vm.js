/* Home Assistant Hyper-V VM control (on the Devices tab's Home
 * Assistant group).
 *
 * Reads GET /api/hyperv and controls the VM via POST /api/hyperv/{start|stop}.
 * The backend shells out to Hyper-V on the host PC and addresses the VM by
 * name, so this is independent of the VM's LAN IP. Stop is confirm-gated (it
 * drops Home Assistant); Start is not. Polled only while the Devices tab is
 * active.
 *
 * The surface is the group's VM row: its meta line (#homeAssistantSummaryState)
 * says the state in words, the avatar badge says alive (up while running,
 * down when it should answer and does not), and the power switch
 * (#homeVmToggle) is the row's one trailing item. The group carries
 * data-vm-state as the machine-readable state hook (tests); IP·MAC and the
 * stale-snapshot detail live in the meta line's hover tooltip.
 */

'use strict';

import { state, els, toast, reportFetchFailure, reportFetchOk } from '../shared/state.js';
import { jsonApi, isAuthRequired } from '../shared/api.js';
import { restoreSnapshot, saveSnapshot, snapshotLabel } from '../shared/snapshots.js';
import { confirmAction } from '../widgets/confirm.js';
import { createTabPollGate, createViewState, ViewState } from '../shared/view-state.js';
import { setToggleState } from '../widgets/toggle.js';

const POLL_MS = 30_000;

let busy = false;       // a start/stop is in flight — disable the toggle, skip overlap
let pending = null;     // 'start' | 'stop' while that action is in flight
const vmView = createViewState('hyperv');

// The `phase` /api/hyperv derives from Hyper-V's State word (VmPhase in
// src/devices/hyperv_client.py). `vm.state` is only the word shown for a
// transitional phase; nothing here decides anything from it.
const VmPhase = Object.freeze({
  RUNNING: 'running',
  OFF: 'off',
  NOT_FOUND: 'not_found',
});

function viewStateFor(vm) {
  if (!vm || vm.phase === VmPhase.NOT_FOUND) return ViewState.EMPTY;
  return vm.available === true ? ViewState.READY : ViewState.ERROR;
}

// The meta line in words, and the avatar badge (design.md avatar: alive and
// nothing else). The modifier is a state hook, never a colour.
const BADGES = { running: 'up', unavailable: 'down' };

function renderSummaryState(text, modifier, title) {
  if (!els.homeAssistantSummaryState) return;
  els.homeAssistantSummaryState.textContent = text.charAt(0).toUpperCase() + text.slice(1);
  els.homeAssistantSummaryState.title = title || '';
  els.homeAssistantSummaryState.className =
    'action-row-meta-text vm-state vm-state-' + modifier;
  if (els.haVmAvatar) {
    const badge = BADGES[modifier];
    if (badge) els.haVmAvatar.dataset.badge = badge;
    else delete els.haVmAvatar.dataset.badge;
  }
}

function renderToggle(on, disabled) {
  if (!els.homeVmToggle) return;
  setToggleState(els.homeVmToggle, on);
  els.homeVmToggle.disabled = !!disabled;
}

function fmtVmUptime(seconds) {
  if (seconds == null) return '';
  const total = Math.max(0, Math.round(Number(seconds)));
  const mins = Math.floor(total / 60);
  if (mins < 1) return 'just now';
  if (mins < 60) return mins + ' min';
  const h = Math.floor(mins / 60);
  const d = Math.floor(h / 24);
  if (d >= 1) return d + 'd ' + (h % 24) + 'h';
  return h + 'h ' + (mins % 60) + 'm';
}

// Status text + the CSS modifier driving its colour.
function statusBadge(vm) {
  if (pending) {
    return { mod: 'transition', text: pending === 'start' ? 'starting…' : 'stopping…' };
  }
  if (!vm || vm.available !== true) {
    return { mod: 'unavailable', text: vm && vm.phase === VmPhase.NOT_FOUND ? 'not found' : 'unavailable' };
  }
  if (vm.phase === VmPhase.RUNNING) {
    const up = fmtVmUptime(vm.uptime_seconds);
    return { mod: 'running', text: up ? 'online · up ' + up : 'online' };
  }
  if (vm.phase === VmPhase.OFF) return { mod: 'off', text: 'off' };
  // Transient Hyper-V states (saved/paused/starting/stopping).
  return { mod: 'transition', text: vm.state };
}

function render(vm) {
  if (els.homeAssistantCard) els.homeAssistantCard.dataset.vmState = vmView.state;
  if (vmView.state === ViewState.LOADING) {
    renderSummaryState('Reading status…', 'transition');
    renderToggle(false, true);
    return;
  }
  if (vmView.state === ViewState.EMPTY) {
    renderSummaryState('VM not found', 'unavailable');
    renderToggle(false, true);
    return;
  }
  if (vmView.state === ViewState.ERROR) {
    renderSummaryState('status unavailable', 'unavailable');
    // An unreachable-but-identified VM can still be started — keep the switch
    // usable for that (the old tile's "Start Home Assistant" action).
    const canStart = !!(vm && vm.name && vm.phase !== VmPhase.NOT_FOUND);
    renderToggle(pending === 'start', busy || !canStart);
    return;
  }

  const available = !!(vm && vm.available === true);
  const running = !!(vm && vm.phase === VmPhase.RUNNING);
  const badge = statusBadge(vm);
  const stale = vmView.state === ViewState.STALE;

  // IP·MAC are hidden per design but kept one hover away; a stale snapshot
  // says so in the text and carries its age in the same tooltip.
  const tip = [];
  if (vm && vm.ip_address) tip.push(vm.ip_address);
  if (vm && vm.mac_address) tip.push(vm.mac_address);
  if (stale) {
    tip.push(vmView.liveUnavailable
      ? vmView.lastUpdatedLabel() + ' · live data unavailable'
      : snapshotLabel('hyperv'));
  }
  renderSummaryState(badge.text + (stale ? ' · cached' : ''), badge.mod, tip.join(' · '));

  // Same on/off switch as AC power / plugs: on = running. Toggling starts
  // (off→on) or stops (on→off, confirm-gated). Disabled while a change is in
  // flight, or when the VM isn't in a settled, actionable state. While
  // pending it slides to the target.
  const actionable = available && (vm.phase === VmPhase.RUNNING || vm.phase === VmPhase.OFF);
  renderToggle(pending ? pending === 'start' : running, busy || !actionable || stale);
}

async function onToggle() {
  if (busy) return;
  const running = !!(state.vm && state.vm.phase === VmPhase.RUNNING);
  const action = running ? 'stop' : 'start';
  if (action === 'stop') {
    const ok = await confirmAction({
      title: 'Shut down Home Assistant?',
      message: 'The VM shuts down gracefully. Voice control and the HA dashboard go offline until you start it again.',
      okLabel: 'Shut down',
      danger: true,
    });
    if (!ok) return;
  }
  busy = true;
  pending = action;
  renderVm();
  toast(action === 'stop' ? 'Shutting down Home Assistant…' : 'Starting Home Assistant…', 'pending');
  try {
    const body = await jsonApi('/api/hyperv/' + action, { method: 'POST' });
    state.vm = (body && body.hyperv) || state.vm;
    saveSnapshot('hyperv', body);
    reportFetchOk('hyperv');
    vmView.set(viewStateFor(state.vm), {
      updatedAt: new Date(),
      liveUnavailable: false,
    });
    toast(action === 'stop' ? 'Home Assistant is shutting down' : 'Home Assistant is starting', 'success');
  } catch (exc) {
    if (!isAuthRequired(exc)) {
      toast(
        action === 'stop'
          ? "Couldn't stop Home Assistant"
          : "Couldn't start Home Assistant",
        'error'
      );
    }
  } finally {
    busy = false;
    pending = null;
    renderVm();
    // A transition was kicked off; re-poll shortly to catch the settled state.
    setTimeout(loadVm, 4_000);
  }
}

export function wireVm() {
  if (!els.homeVmToggle) return;
  els.homeVmToggle.addEventListener('click', onToggle);
}

export function renderVm() {
  render(state.vm);
}

export async function loadVm() {
  if (!state.vm) {
    vmView.set(ViewState.LOADING, { liveUnavailable: false });
    renderVm();
  }
  try {
    const body = await jsonApi('/api/hyperv');
    reportFetchOk('hyperv');
    saveSnapshot('hyperv', body);
    state.vm = (body && body.hyperv) || null;
    vmView.set(viewStateFor(state.vm), {
      updatedAt: new Date(),
      liveUnavailable: false,
    });
    renderVm();
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    vmView.set(state.vm && state.vm.available === true ? ViewState.STALE : ViewState.ERROR, {
      liveUnavailable: true,
    });
    reportFetchFailure(
      'hyperv',
      { message: 'live data unavailable' },
      'Home Assistant VM'
    );
    renderVm();
  }
}

export function restoreVmSnapshot() {
  const body = restoreSnapshot('hyperv');
  if (!body) return;
  state.vm = (body && body.hyperv) || null;
  vmView.set(state.vm && state.vm.available === true ? ViewState.STALE : viewStateFor(state.vm), {
    updatedAt: state.snapshotUpdatedAt.hyperv,
    liveUnavailable: false,
  });
  renderVm();
}

export const onVmTab = createTabPollGate(loadVm, 'iot', POLL_MS);
