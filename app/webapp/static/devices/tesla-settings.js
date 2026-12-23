/* Settings › Tesla and charger: data collection, the request budget, the charger.
 *
 * One GET/PUT endpoint (/api/settings/tesla), read each time Settings or the
 * budget sheet opens, never on a poll. Numbers save on blur and the switch on
 * tap; each PUT sends only the edited field, and a refused save rolls the
 * field back to what is stored. The limits come from the server. A request
 * count the server could not read shows as Unknown, never as zero.
 *
 * The wire uses seconds and a 0-1 share; the page shows minutes and a
 * percentage. FIELDS holds that conversion in `unit`.
 */

'use strict';

import { toast } from '../shared/state.js';
import { jsonApi, isAuthRequired } from '../shared/api.js';
import { trimNum } from '../shared/format.js';
import { onSettingsSheetOpen } from '../settings/settings.js';
import { setToggleState, wireToggle } from '../widgets/toggle.js';

const ENDPOINT = '/api/settings/tesla';
const FIELDS = [
  { id: 'teslaActiveMin', key: 'active_interval_s', unit: 60, label: 'The driving interval', suffix: ' min' },
  { id: 'teslaIdleMin', key: 'idle_interval_s', unit: 60, label: 'The parked interval', suffix: ' min' },
  { id: 'teslaUsableKwh', key: 'usable_kwh', unit: 1, label: 'The usable battery', suffix: ' kWh' },
  { id: 'teslaHomeRadius', key: 'home_radius_m', unit: 1, label: 'The home radius', suffix: ' m' },
  { id: 'teslaBudgetPct', key: 'budget_share', unit: 0.01, label: 'The budget', suffix: ' %' },
];

let current = null;

function el(id) {
  return document.getElementById(id);
}

function setText(id, text) {
  el(id).textContent = text;
}

function shown(value, unit) {
  return trimNum(Number((value / unit).toFixed(2)));
}

function minutes(seconds) {
  return shown(seconds, 60);
}

function usd(requests, budget) {
  return '$' + (requests * budget.usd_per_request).toFixed(2);
}

function requestsLine(requests, budget) {
  return requests.toLocaleString('en-GB') + ' · ' + usd(requests, budget);
}

function setRowValue(id, text, attention) {
  const value = el(id);
  value.textContent = text;
  if (attention) value.dataset.tone = 'attention';
  else delete value.dataset.tone;
}

function guardNote(budget) {
  if (budget.guard === 'paused') return 'The budget is used up. The car is not read until next month.';
  if (budget.guard === 'slowed') {
    return 'Slowed to stay inside the budget: every ' + minutes(budget.active_interval_s) +
      ' min while driving or charging, ' + minutes(budget.idle_interval_s) + ' min while parked.';
  }
  return 'On course. If the month is heading over the budget, the car is read less often.';
}

// "Counted since 22 Dec": only when the count began after the month did.
function countedNote(budget) {
  const since = budget.counted_since;
  if (!since) return 'No request counted yet.';
  const day = new Date(since + 'T00:00:00');
  const now = new Date();
  if (day <= new Date(now.getFullYear(), now.getMonth(), 1)) return '';
  return 'Counted since ' + day.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' }) +
    '. Earlier requests this month are not included.';
}

function renderBudget(budget) {
  if (!budget) {
    setRowValue('teslaBudgetValue', 'Unknown', true);
    setText('teslaGuardNote', 'The request count could not be read, so the car is not read either.');
    ['teslaBudgetLimit', 'teslaToday', 'teslaMonth', 'teslaProjected'].forEach(function (id) { setText(id, 'Unknown'); });
    el('teslaCountedNote').hidden = true;
    return;
  }
  const spent = usd(budget.month_requests, budget) + ' of $' + trimNum(budget.allowance_usd);
  const word = { slowed: 'Slowed · ', paused: 'Paused · ' }[budget.guard] || '';
  setRowValue('teslaBudgetValue', word + spent, !!word);
  setText('teslaGuardNote', guardNote(budget));
  setText('teslaBudgetLimit', requestsLine(budget.budget_requests, budget));
  setText('teslaToday', requestsLine(budget.today_requests, budget));
  setText('teslaMonth', requestsLine(budget.month_requests, budget));
  setText('teslaProjected', requestsLine(budget.projected_requests, budget));
  const counted = countedNote(budget);
  el('teslaCountedNote').hidden = !counted;
  setText('teslaCountedNote', counted);
}

// A charger that is set up but did not answer is unknown, not disconnected.
function chargerHint(charger) {
  if (!charger.identified) return 'Not identified';
  if (!charger.configured) return 'Identified, not set up';
  return charger.read ? 'Connected' : 'Unknown, not answering';
}

function render() {
  if (!current) return;
  const settings = current.settings;
  const every = minutes(settings.active_interval_s) + ' / ' + minutes(settings.idle_interval_s) + ' min';
  setRowValue('teslaCollectionValue', !settings.enabled ? 'Off' : current.configured ? 'On · ' + every : 'Car not set up',
    settings.enabled && !current.configured);
  setToggleState(el('teslaEnabled'), settings.enabled);
  FIELDS.forEach(function (field) {
    const input = el(field.id);
    const limit = current.limits[field.key];
    input.min = shown(limit.min, field.unit);
    input.max = shown(limit.max, field.unit);
    input.value = shown(settings[field.key], field.unit);
  });
  const secrets = current.credentials;
  setText('teslaClientId', secrets.client_id ? 'Set' : 'Not set');
  setText('teslaClientSecret', secrets.client_secret ? 'Set' : 'Not set');
  setText('teslaLogin', secrets.login ? 'Set' : 'Not set');
  renderBudget(current.budget);

  const charger = current.charger;
  setRowValue('teslaChargerValue', charger.identified ? charger.name : 'Unknown');
  setText('teslaChargerHint', chargerHint(charger));
}

export async function loadTeslaSettings() {
  try {
    current = await jsonApi(ENDPOINT);
    render();
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    console.warn('Tesla settings unavailable', exc);
    setRowValue('teslaCollectionValue', 'Unknown', true);
    setRowValue('teslaBudgetValue', 'Unknown', true);
    setRowValue('teslaChargerValue', 'Unknown', true);
    setText('teslaChargerHint', 'No answer');
  }
}

async function save(key, value, label) {
  try {
    current = await jsonApi(ENDPOINT, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ [key]: value }),
    });
    render();
    toast('Tesla settings saved', 'success');
  } catch (exc) {
    render();  // back to what is stored
    if (!isAuthRequired(exc)) toast(label + ' was not saved', 'error');
  }
}

function saveField(field) {
  const input = el(field.id);
  if (!current) return;
  if (input.value === shown(current.settings[field.key], field.unit)) return;
  const typed = Number(input.value);
  if (!input.value || typed < Number(input.min) || typed > Number(input.max)) {
    toast(field.label + ' must be between ' + input.min + ' and ' + input.max + field.suffix, 'error');
    render();
    return;
  }
  save(field.key, Number((typed * field.unit).toFixed(4)), field.label);
}

export function onTeslaSettingsTab(tab) {
  if (tab === 'settings') loadTeslaSettings();
}

export function wireTeslaSettings() {
  onSettingsSheetOpen('teslaBudgetSheet', loadTeslaSettings);
  wireToggle(el('teslaEnabled'), function (on) { save('enabled', on, 'The collection switch'); });
  FIELDS.forEach(function (field) {
    el(field.id).addEventListener('blur', function () { saveField(field); });
  });
}
