/* Settings › Blind timing: every blind's travel seconds and timing group, and
 * the guided calibration that measures them.
 *
 * Each field saves as it changes (PUT /api/blinds/timing/{id}). Calibration is
 * four taps: Start down, then at the bottom; Start up, then at the top. The
 * server does the timing, so a phone that sleeps does not skew it. Closing
 * the dialog mid-run stops the blind. */

'use strict';

import { jsonApi } from '../shared/api.js';
import { showToast } from '../_vendored/surfaces/toast/toast.js';
import { friendlyError } from '../shared/format.js';
import { sheet } from '../widgets/sheet.js';
import { onSettingsSheetOpen } from '../settings/settings.js';

const STEPS = [
  { direction: 'down', step: 'start', label: 'Start down',
    text: 'Put the blind fully up, then press Start down.' },
  { direction: 'down', step: 'done', label: 'It is at the bottom',
    text: 'The blind is going down. Press the button as soon as it looks fully down, even if the motor still runs.' },
  { direction: 'up', step: 'start', label: 'Start up',
    text: 'Down time saved. Now press Start up.' },
  { direction: 'up', step: 'done', label: 'It is at the top',
    text: 'The blind is going up. Press the button as soon as it stops at the top.' },
];

let blinds = [];
let calibrating = null;  // { id, index }
let shell = null;

const byId = function (id) { return document.getElementById(id); };
const url = function (id) { return '/api/blinds/timing/' + encodeURIComponent(id); };
const post = function (method, path, body) {
  return jsonApi(path, {
    method: method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
};

// The page's toast sits under a modal sheet, so each sheet raises its own.
function note(dialogId, message, kind) {
  showToast(message, kind, { host: byId(dialogId).querySelector('.sheet-toast') });
}

function timed(card) { return card.down_s !== null && card.up_s !== null; }

function renderValue() {
  const value = byId('blindTimingValue');
  if (!value) return;
  value.textContent = blinds.length
    ? blinds.filter(timed).length + ' of ' + blinds.length + ' timed'
    : 'No blinds';
}

function field(card, key, label, type) {
  const row = document.createElement('label');
  row.className = 'row';
  const text = document.createElement('span');
  text.textContent = label;
  const input = document.createElement('input');
  input.type = type;
  input.className = 'input-native';
  input.dataset.field = key;
  input.dataset.track = 'settings.blind-timing-field';
  input.setAttribute('aria-label', label + ', ' + card.name);
  if (type === 'number') {
    input.min = '3';
    input.max = '300';
    input.step = '0.5';
    input.inputMode = 'decimal';
  } else {
    input.setAttribute('list', 'blindTimingGroups');
  }
  input.value = card[key] === null ? '' : card[key];
  input.addEventListener('change', function () {
    const raw = input.value.trim();
    const change = {};
    change[key] = type === 'number' ? (raw === '' ? null : Number(raw)) : raw;
    save(card.device_id, change);
  });
  row.append(text, input);
  return row;
}

function item(card) {
  const box = document.createElement('section');
  box.className = 'blind-timing-item';
  box.dataset.deviceId = card.device_id;
  const title = document.createElement('h3');
  title.textContent = card.name;
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'button-tint';
  button.dataset.track = 'settings.blind-recalibrate';
  button.textContent = timed(card) ? 'Re-calibrate' : 'Calibrate';
  button.setAttribute('aria-label', button.textContent + ' ' + card.name);
  button.addEventListener('click', function () { openCalibration(card, button); });
  box.append(
    title,
    field(card, 'down_s', 'Down (s)', 'number'),
    field(card, 'up_s', 'Up (s)', 'number'),
    field(card, 'group', 'Group', 'text'),
    button,
  );
  return box;
}

function render() {
  renderValue();
  const list = byId('blindTimingList');
  list.replaceChildren(...blinds.map(item));
  const groups = [...new Set(blinds.map(function (b) { return b.group; }).filter(Boolean))];
  byId('blindTimingGroups').replaceChildren(...groups.map(function (group) {
    const option = document.createElement('option');
    option.value = group;
    return option;
  }));
  const note = byId('blindTimingNote');
  note.textContent = blinds.length ? '' : 'No blinds found.';
  note.hidden = !note.textContent;
}

function apply(body) {
  blinds = body.blinds;
  render();
  document.dispatchEvent(new CustomEvent('blind-timing:changed'));
}

async function load() {
  try {
    blinds = (await jsonApi('/api/blinds/timing')).blinds;
    render();
  } catch (exc) {
    blinds = [];
    render();
    byId('blindTimingValue').textContent = 'Unknown';
    const note = byId('blindTimingNote');
    note.textContent = friendlyError(exc, 'Failed to load blind timing.');
    note.hidden = false;
  }
}

async function save(id, change) {
  try {
    apply(await post('PUT', url(id), change));
    note('blindTimingSheet', 'Saved', 'success');
  } catch (exc) {
    note('blindTimingSheet', friendlyError(exc, 'Failed to save'), 'error');
    load();
  }
}

// ------------------------------------------------------------- calibration
function renderStep() {
  const step = STEPS[calibrating.index];
  byId('blindCalibrateText').textContent = step.text;
  byId('blindCalibrateStep').textContent = step.label;
}

function openCalibration(card, trigger) {
  calibrating = { id: card.device_id, index: 0 };
  byId('blindCalibrateName').textContent = 'Calibrate ' + card.name;
  renderStep();
  shell.open(trigger);
}

async function nextStep() {
  const run = calibrating;
  const step = STEPS[run.index];
  const button = byId('blindCalibrateStep');
  button.disabled = true;
  try {
    const body = await post('POST', url(run.id) + '/calibrate',
      { direction: step.direction, step: step.step });
    if (calibrating !== run) {
      // Closed while Start was in flight: the blind is moving, so stop it.
      if (step.step === 'start') cancelRun(run.id, step.direction);
      return;
    }
    apply(body);
    run.index += 1;
    if (run.index < STEPS.length) {
      renderStep();
    } else {
      calibrating = null;
      shell.close();
      note('blindTimingSheet', 'Blind calibrated', 'success');
    }
  } catch (exc) {
    note('blindCalibrateDialog', friendlyError(exc, 'Failed'), 'error');
    // A voided or failed run starts again from that direction's Start.
    if (calibrating === run && step.step === 'done') {
      run.index -= 1;
      renderStep();
    }
  } finally {
    button.disabled = false;
  }
}

function cancelRun(id, direction) {
  post('POST', url(id) + '/calibrate', { direction: direction, step: 'cancel' })
    .catch(function (exc) { note('blindTimingSheet', friendlyError(exc, 'Stop failed'), 'error'); });
}

function abandon() {
  const run = calibrating;
  calibrating = null;
  if (!run || STEPS[run.index].step !== 'done') return;
  cancelRun(run.id, STEPS[run.index].direction);
}

export function onBlindTimingTab(tab) {
  if (tab === 'settings') load();
}

export function wireBlindTiming() {
  shell = sheet(byId('blindCalibrateDialog'), {
    model: 'instant',
    closeButton: byId('blindCalibrateClose'),
    onClose: abandon,
    // The list re-renders after each step, so the opener may be gone.
    fallbackFocus: function () { return byId('blindTimingSheet').querySelector('.detail-close'); },
  });
  byId('blindCalibrateStep').addEventListener('click', nextStep);
  onSettingsSheetOpen('blindTimingSheet', load);
}
