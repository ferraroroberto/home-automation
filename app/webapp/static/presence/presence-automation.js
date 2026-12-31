/* Presence — alarm-automation knobs (split out of ./presence.js).
 *
 * Owns GET/PUT /api/presence/automation (arm-away delay, stale threshold,
 * disarm-on-arrival) and the "kids home" override (PUT
 * /api/presence/kids_home_override) that makes the everyone-away webhook arm
 * perimeter instead of full, plus the one-shot "Don't arm when away" override
 * (PUT /api/presence/skip_away_arm_override). Calls back into ./presence.js's
 * loadPresence() after either write so the switch reflects it immediately.
 */

'use strict';

import { bindNumberRow, showNumberRow } from '../_vendored/controls/row-control/number-row.js';
import { state, els, toast } from '../shared/state.js';
import { jsonApi, reportActionFailure } from '../shared/api.js';
import { setToggleState, isToggleOn, wireToggle } from '../widgets/toggle.js';
import { loadPresence, presenceById, presenceEntityLabel } from './presence.js';

// Kids home is a switch on the Security glance card,
// live only once presence has been read.
function renderKidsHomeToggle(viewReady) {
  if (!els.presenceKidsHome) return;
  setToggleState(els.presenceKidsHome, !!(state.presence && state.presence.kids_home_override));
  els.presenceKidsHome.disabled = !viewReady;
}

const SKIP_AWAY_ARM_IDLE_META = 'Once — turns off after use';

// Time only when set today, so the meta line fits a phone row.
function fmtSetAt(value) {
  const date = new Date(value);
  if (!value || Number.isNaN(date.getTime())) return '';
  const today = date.toDateString() === new Date().toDateString();
  return date.toLocaleString([], today
    ? { hour: '2-digit', minute: '2-digit' }
    : { weekday: 'short', hour: '2-digit', minute: '2-digit' });
}

// One-shot: the server clears it after skipping an away-arm or on the first
// arrival home, and the tab's presence poll flips the switch off. A clear the
// server could not save keeps the switch on and says so.
function renderSkipAwayArmToggle(viewReady) {
  if (!els.presenceSkipAwayArm) return;
  const presence = state.presence || {};
  const active = !!presence.skip_away_arm_override;
  setToggleState(els.presenceSkipAwayArm, active);
  els.presenceSkipAwayArm.disabled = !viewReady;
  if (!els.presenceSkipAwayArmMeta) return;
  let meta = SKIP_AWAY_ARM_IDLE_META;
  if (active && presence.skip_away_arm_clear === 'not_confirmed') {
    meta = 'Turn-off not confirmed — still on';
  } else if (active) {
    const setAt = fmtSetAt(presence.skip_away_arm_override_at);
    meta = (setAt ? 'Since ' + setAt + ' · ' : '') + 'clears on away/return';
  }
  els.presenceSkipAwayArmMeta.textContent = meta;
}

// Both override switches on the Security glance card.
export function renderGlanceOverrides(viewReady) {
  renderKidsHomeToggle(viewReady);
  renderSkipAwayArmToggle(viewReady);
}

export function renderPresenceAutomationNote() {
  if (!els.presenceAutomationNote || !els.presenceAutoEnabled || !els.presenceDisarmOnArrival) return;
  const entities = (state.presence && state.presence.entities) || [];
  const hasWebhookPerson = entities.some(function (entity) {
    return entity.source === 'webhook' && !entity.hidden;
  });
  const anyAutomationOn = isToggleOn(els.presenceAutoEnabled) || isToggleOn(els.presenceDisarmOnArrival);
  const auto = state.presenceAutomation || {};
  const blockedIds = Array.isArray(auto.arm_blocked_person_ids) ? auto.arm_blocked_person_ids : [];
  if (anyAutomationOn && !hasWebhookPerson) {
    els.presenceAutomationNote.textContent = 'Configure iOS Shortcut arrive/leave webhooks before enabling alarm automation. Browser GPS and Find My diagnostics do not drive arm/disarm.';
    els.presenceAutomationNote.hidden = false;
  } else if (auto.arm_blocked && blockedIds.length) {
    // Someone else left, but auto-arm is waiting on these people's
    // presence to flip to "away" - surfaces the block instead of it looking
    // like the feature silently isn't working.
    const names = blockedIds.map(function (id) {
      const entity = presenceById(id);
      return entity ? presenceEntityLabel(entity) : id;
    }).join(', ');
    els.presenceAutomationNote.textContent = 'Auto-arm not active: ' + names + ' still reported home.';
    els.presenceAutomationNote.hidden = false;
  } else {
    els.presenceAutomationNote.hidden = true;
    els.presenceAutomationNote.textContent = '';
  }
}

// "Kids home" override: when on, the everyone-away webhook arms perimeter
// instead of full. Auto-resets server-side on the next disarm-on-arrival.
async function toggleKidsHome() {
  const next = !(state.presence && state.presence.kids_home_override);
  try {
    await jsonApi('/api/presence/kids_home_override', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ active: next }),
    });
    await loadPresence();
    toast(next ? 'Kids home on · perimeter when away' : 'Kids home off', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Kids home toggle failed');
  }
}

async function toggleSkipAwayArm() {
  const next = !(state.presence && state.presence.skip_away_arm_override);
  try {
    await jsonApi('/api/presence/skip_away_arm_override', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ active: next }),
    });
    await loadPresence();
    toast(next ? "Don't arm when away on · clears on next away or return" : "Don't arm when away off", 'success');
  } catch (exc) {
    reportActionFailure(exc, "Don't arm when away toggle failed");
  }
}

// The Settings row's value: which of the two automations are on.
function renderPresenceAutomationValue() {
  if (!els.presenceAutomationValue) return;
  const cfg = state.presenceAutomation || {};
  const arm = cfg.auto_arm_enabled === true;
  const disarm = cfg.auto_disarm_enabled === true;
  els.presenceAutomationValue.textContent = arm && disarm
    ? 'Arm and disarm'
    : arm ? 'Arm on leaving' : disarm ? 'Disarm on arrival' : 'Off';
}

export async function loadPresenceAutomation() {
  if (!els.presenceAutoEnabled) return;
  try {
    state.presenceAutomation = await jsonApi('/api/presence/automation');
    const cfg = state.presenceAutomation || {};
    setToggleState(els.presenceAutoEnabled, cfg.auto_arm_enabled === true);
    showNumberRow(els.presenceArmMinutes, Math.round((Number(cfg.arm_away_after_s) || 0) / 60));
    showNumberRow(els.presenceStaleMinutes, Math.round((Number(cfg.stale_after_s) || 3600) / 60));
    setToggleState(els.presenceDisarmOnArrival, cfg.auto_disarm_enabled === true);
    renderPresenceAutomationNote();
    renderPresenceAutomationValue();
  } catch (exc) {
    reportActionFailure(exc, 'Automation settings failed');
  }
}

async function savePresenceAutomation() {
  const payload = {
    auto_arm_enabled: isToggleOn(els.presenceAutoEnabled),
    arm_away_after_s: Math.max(0, Number(els.presenceArmMinutes.dataset.saved || 0)) * 60,
    stale_after_s: Math.max(1, Number(els.presenceStaleMinutes.dataset.saved || 1)) * 60,
    auto_disarm_enabled: isToggleOn(els.presenceDisarmOnArrival),
  };
  try {
    state.presenceAutomation = await jsonApi('/api/presence/automation', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    renderPresenceAutomationNote();
    renderPresenceAutomationValue();
    toast('Automation saved', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Automation save failed');
  }
}

export function wirePresenceAutomationControls() {
  if (els.presenceKidsHome) els.presenceKidsHome.addEventListener('click', toggleKidsHome);
  if (els.presenceSkipAwayArm) els.presenceSkipAwayArm.addEventListener('click', toggleSkipAwayArm);
  [els.presenceArmMinutes, els.presenceStaleMinutes].forEach(function (el) {
    if (el) bindNumberRow(el, savePresenceAutomation);
  });
  wireToggle(els.presenceAutoEnabled, savePresenceAutomation);
  wireToggle(els.presenceDisarmOnArrival, savePresenceAutomation);
}
