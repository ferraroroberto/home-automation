/* Settings › Energy › Contracted power: the kW, the meter's trip curve, and
 * the warning settings.
 *
 * One GET/PUT endpoint (/api/energy/contracted-power). The kW and the warning
 * point save on blur, the switches on click; each PUT sends only the edited
 * field, so two quick edits never write a stale value over each other. A
 * rejected save rolls the field back to what is stored. The curve is
 * read-only and comes from the server, the same table the monitor warns from
 * (docs/contracted-power.md).
 *
 * The warning point is a fraction on the wire and a percentage on screen; the
 * conversion lives in the two places below.
 */

'use strict';

import { toast } from '../shared/state.js';
import { jsonApi, isAuthRequired } from '../shared/api.js';
import { trimNum } from '../shared/format.js';
import { setToggleState, wireToggle } from '../widgets/toggle.js';

const ENDPOINT = '/api/energy/contracted-power';
const NOT_CONFIGURED_NOTE =
  'Telegram is not configured — set bot_token and chat_id in config/notify_config.json to receive the message.';
const NO_TARIFF_NOTE =
  'No tariff is configured yet — copy config/tariff.sample.json to config/tariff.json to set the contracted power.';

let current = null;

function el(id) {
  return document.getElementById(id);
}

function formatSeconds(seconds) {
  if (seconds >= 3600) return trimNum(seconds / 3600) + ' h';
  if (seconds >= 60) return trimNum(seconds / 60) + ' min';
  return trimNum(seconds) + ' s';
}

// One line per band: "Up to 1.45 × (6.7 kW): about 10 min".
function renderCurve(curve, kw) {
  const list = el('contractedPowerCurve');
  if (!list) return;
  list.textContent = '';
  let lower = 1;
  (curve || []).forEach(function (band) {
    const li = document.createElement('li');
    const at = band.up_to === null
      ? 'Above ' + trimNum(lower) + ' ×'
      : 'Up to ' + trimNum(band.up_to) + ' ×';
    const limit = band.up_to === null ? lower : band.up_to;
    const watts = kw ? ' (' + trimNum(Math.round(kw * limit * 10) / 10) + ' kW)' : '';
    li.textContent = at + watts + ': trips in as little as ' + formatSeconds(band.seconds);
    list.appendChild(li);
    if (band.up_to !== null) lower = band.up_to;
  });
}

function render() {
  const data = current;
  if (!data) return;
  const prefs = data.prefs || {};
  const kw = data.contracted_power_kw;
  const value = el('contractedPowerValue');
  if (value) {
    value.textContent = kw
      ? trimNum(kw) + ' kW' + (prefs.enabled ? ' · warning on' : '')
      : 'Not set';
  }
  const kwInput = el('contractedPowerKw');
  if (kwInput) {
    kwInput.value = kw ? trimNum(kw) : '';
    kwInput.disabled = !data.tariff_configured;
  }
  const pct = el('contractedPowerWarnPct');
  if (pct) pct.value = trimNum(Math.round((prefs.warn_fraction || 0.5) * 100));
  setToggleState(el('contractedPowerEnabled'), prefs.enabled === true);
  setToggleState(el('contractedPowerTelegram'), prefs.telegram === true);
  setToggleState(el('contractedPowerVoice'), prefs.voice === true);
  renderCurve(data.curve, kw);

  const note = el('contractedPowerNote');
  if (note) {
    const text = !data.tariff_configured
      ? NO_TARIFF_NOTE
      : (prefs.telegram && !data.telegram_configured ? NOT_CONFIGURED_NOTE : '');
    note.hidden = !text;
    note.textContent = text;
  }
}

export async function loadContractedPower() {
  if (!el('contractedPowerKw')) return;
  try {
    current = await jsonApi(ENDPOINT);
    render();
  } catch (exc) {
    if (!isAuthRequired(exc)) toast('Contracted power failed to load', 'error');
  }
}

async function saveField(key, value, label) {
  const body = {};
  body[key] = value;
  try {
    current = await jsonApi(ENDPOINT, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    render();
    toast('Contracted power saved', 'success');
  } catch (exc) {
    render();  // roll the field back to what is stored
    if (!isAuthRequired(exc)) toast("Couldn't save " + label, 'error');
  }
}

function saveKw() {
  const input = el('contractedPowerKw');
  if (!input || !current) return;
  const kw = Number(input.value);
  if (!Number.isFinite(kw) || kw <= 0) {
    render();
    toast('Contracted power must be above 0 kW', 'error');
    return;
  }
  if (kw === current.contracted_power_kw) return;
  saveField('contracted_power_kw', kw, 'the contracted power');
}

function saveWarnPct() {
  const input = el('contractedPowerWarnPct');
  if (!input || !current) return;
  const pct = Number(input.value);
  if (!Number.isFinite(pct) || pct < 10 || pct > 90) {
    render();
    toast('The warning point must be between 10 and 90 %', 'error');
    return;
  }
  const fraction = pct / 100;
  if (fraction === (current.prefs || {}).warn_fraction) return;
  saveField('warn_fraction', fraction, 'the warning point');
}

export function wireContractedPower() {
  if (!el('contractedPowerKw')) return;
  el('contractedPowerKw').addEventListener('blur', saveKw);
  el('contractedPowerWarnPct').addEventListener('blur', saveWarnPct);
  wireToggle(el('contractedPowerEnabled'), function (on) { saveField('enabled', on, 'the warning switch'); });
  wireToggle(el('contractedPowerTelegram'), function (on) { saveField('telegram', on, 'the Telegram switch'); });
  wireToggle(el('contractedPowerVoice'), function (on) { saveField('voice', on, 'the voice switch'); });
}
