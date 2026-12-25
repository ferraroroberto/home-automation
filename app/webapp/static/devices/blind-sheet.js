/* The blind sheet, opened from a blind row: Up · Stop · Down, the ¼ ½ ¾ down
 * presets and the last recorded position.
 *
 * A blind reports no position, so the estimate is the server's, worked out
 * from the commands it sent and the calibrated travel time
 * (GET /api/blinds/timing). It is read on open and after each command, and
 * once more when a moving blind is due to arrive. */

'use strict';

import { jsonApi } from '../shared/api.js';
import { friendlyError } from '../shared/format.js';
import { showToast } from '../_vendored/surfaces/toast/toast.js';
import { sheet } from '../widgets/sheet.js';
import { openSettingsSheet } from '../settings/settings.js';
import { blindVerbs, coverAction, deviceById, openPlugDetail, plugLabel } from './plugs.js';

let blindId = null;
let timer = null;

const byId = function (id) { return document.getElementById(id); };

let shell = null;

// The page's toast sits under a modal sheet, so the sheet raises its own.
function note(message, kind) {
  showToast(message, kind, {
    host: byId('blindSheet').querySelector('.sheet-toast'),
    ms: kind === 'pending' ? 0 : undefined,
  });
}

const UNKNOWN_WHY = {
  no_full_move: 'No full move recorded yet.',
  from_unknown: 'A move began from an unknown position.',
  unconfirmed: 'The last command was not confirmed.',
};

// "set 10:32", with the day in front once it is not today's.
function setAt(seconds) {
  const at = new Date(seconds * 1000);
  const time = at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if (at.toDateString() === new Date().toDateString()) return 'set ' + time;
  return 'set ' + at.toLocaleDateString([], { day: 'numeric', month: 'short' }) + ' ' + time;
}

function positionText(card) {
  if (card.moving) return card.moving === 'close' ? 'Moving down' : 'Moving up';
  if (card.position === null) return 'Position unknown';
  const where = card.position <= 0 ? 'Fully up'
    : card.position >= 1 ? 'Fully down'
    : 'About ' + Math.round(card.position * 100) + '% down';
  return card.position_at ? where + ' \u00b7 ' + setAt(card.position_at) : where;
}

function hintText(card, timed) {
  if (!timed) return 'Calibrate this blind in Blind timing to use the presets.';
  if (card.position === null && !card.moving) {
    return (UNKNOWN_WHY[card.unknown_reason] || UNKNOWN_WHY.no_full_move) + ' A preset goes fully up first.';
  }
  return 'Wall switch and vendor app moves are not seen. A full Up or Down resets this.';
}

function render(card) {
  const timed = !!card && card.down_s !== null && card.up_s !== null;
  byId('blindSheetPosition').textContent = card ? positionText(card) : 'Position unknown';
  byId('blindSheetTimingMeta').textContent = timed
    ? card.down_s + ' s down, ' + card.up_s + ' s up'
    : 'Not timed';
  byId('blindSheet').querySelectorAll('[data-preset]').forEach(function (btn) {
    btn.disabled = !timed;
  });
  const hint = byId('blindSheetNote');
  hint.textContent = card ? hintText(card, timed) : '';
  hint.hidden = !hint.textContent;
}

async function refresh() {
  clearTimeout(timer);
  const id = blindId;
  if (!id) return;
  try {
    const body = await jsonApi('/api/blinds/timing');
    if (id !== blindId) return;
    const card = body.blinds.find(function (b) { return b.device_id === id; });
    render(card);
    // An untimed blind has no arrival to wait for.
    if (card && card.moving && card.remaining_s > 0) {
      timer = setTimeout(refresh, card.remaining_s * 1000 + 600);
    }
  } catch (exc) {
    if (id === blindId) render(null);
  }
}

async function goTo(preset) {
  const id = blindId;
  try {
    note('Sending…', 'pending');
    const body = await jsonApi('/api/tuya/' + encodeURIComponent(id) + '/preset', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ preset: preset }),
    });
    note(body.status === 'there'
      ? 'Already there'
      : body.goes_up_first ? 'Going fully up first' : 'Moving', 'success');
  } catch (exc) {
    note(friendlyError(exc, 'Failed'), 'error');
  }
  refresh();
}

function open(id, trigger) {
  const device = deviceById(id);
  if (!device) return;
  blindId = id;
  const name = plugLabel(device) || 'Blind';
  byId('blindSheetName').textContent = name;
  byId('blindSheetVerbs').replaceChildren(blindVerbs(name, function (action) {
    coverAction(device, action, note).then(refresh);
  }));
  byId('blindSheetPosition').textContent = 'Reading…';
  shell.open(trigger);
  refresh();
}

export function wireBlindSheet() {
  const dialog = byId('blindSheet');
  shell = sheet(dialog, {
    model: 'instant',
    closeButton: byId('blindSheetClose'),
    doneButton: byId('blindSheetDone'),
    fallbackFocus: function () {
      return document.querySelector(
        '.blind-row[data-device-id="' + CSS.escape(blindId || '') + '"] .action-row-main');
    },
    onClose: function () {
      clearTimeout(timer);
      blindId = null;
    },
  });
  dialog.querySelectorAll('[data-preset]').forEach(function (btn) {
    btn.addEventListener('click', function () { goTo(Number(btn.dataset.preset)); });
  });
  byId('blindSheetEdit').addEventListener('click', function () {
    openPlugDetail(blindId, byId('blindSheetEdit'));
  });
  byId('blindSheetTiming').addEventListener('click', function () {
    openSettingsSheet('blindTimingSheet', byId('blindSheetTiming'));
  });
  // A rename saved on top of the sheet, or a timing edit, shows at once.
  document.addEventListener('plugs:rendered', function () {
    const device = blindId && deviceById(blindId);
    if (device) byId('blindSheetName').textContent = plugLabel(device) || 'Blind';
  });
  document.addEventListener('blind-timing:changed', refresh);
  document.addEventListener('blind:open', function (ev) {
    open(ev.detail.id, ev.detail.trigger);
  });
}
