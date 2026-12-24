/* AC presets — save every AC setting as one named set, and load it back.
 *
 * The AC tab's Presets row opens one instant sheet (sheet.js) with four pages:
 * the list, one preset, a name for a new one, and the confirm step of a load.
 * A load is the one action that moves units in the house, so its page lists
 * what switches now, as the server works it out, before anything is sent.
 *
 * The list is read when the AC tab opens and after a change, never on a poll:
 * presets change only when someone changes them.
 */

'use strict';

import { jsonApi, isAuthRequired } from '../shared/api.js';
import { friendlyError } from '../shared/format.js';
import { showToast } from '../_vendored/surfaces/toast/toast.js';
import { confirmAction } from '../widgets/confirm.js';
import { chipEl } from '../widgets/chip.js';
import { rowEl } from '../widgets/row.js';
import { sheet } from '../widgets/sheet.js';
import { modeLabel } from './unit-format.js';

const ENDPOINT = '/api/hvac/presets';
// A load writes to each unit in turn over the cloud, a few seconds apiece.
const LOAD_TIMEOUT_MS = 120_000;
const MAX_NAME = 40;
const MAX_DESCRIPTION = 1000;

// This sheet's own elements by id; nothing else reads them.
const els = Object.fromEntries([
  'acPresetAdd', 'acPresetAskLoad', 'acPresetConfirmNote', 'acPresetDelete', 'acPresetDescription',
  'acPresetDescriptionRow', 'acPresetDownload', 'acPresetFacts', 'acPresetFile', 'acPresetImport', 'acPresetList', 'acPresetLoad',
  'acPresetName', 'acPresetNameRow', 'acPresetNewName', 'acPresetNewSave', 'acPresetNote',
  'acPresetReplace', 'acPresetReplaceRow', 'acPresetSwitches', 'acPresetsBack', 'acPresetsClose',
  'acPresetsDialog', 'acPresetsDone', 'acPresetsRow', 'acPresetsTitle', 'acPresetsValue',
].map(function (id) { return [id, document.getElementById(id)]; }));

// The last listing read: null until the first one lands, and again after a
// failed read, so the row never shows a preset it could not confirm.
let listing = null;
let failed = false;
let openId = null;
let busy = false;
let afterLoad = null;
let presetsSheet = null;

// The open sheet speaks on its own toast, since the page's would sit under its
// top layer. A load can outlast the sheet, so a closed one uses the page's.
function notify(words, kind) {
  showToast(words, kind, {
    ms: kind === 'pending' ? 0 : undefined,
    host: els.acPresetsDialog.open ? els.acPresetsDialog.querySelector('.sheet-toast') : null,
  });
}

function reportFailure(exc, label, fallback) {
  if (!isAuthRequired(exc)) notify(label + ': ' + friendlyError(exc, fallback), 'error');
}

function presetUrl(id, tail) {
  return ENDPOINT + '/' + encodeURIComponent(id) + (tail || '');
}

function openPreset() {
  return listing && listing.presets.find(function (p) { return p.id === openId; });
}

function savedOn(preset) {
  return new Date(preset.saved_at * 1000).toLocaleDateString('en-GB', {
    day: 'numeric', month: 'short', year: 'numeric',
  });
}

function count(n, word) {
  return n + ' ' + word + (n === 1 ? '' : 's');
}

// ------------------------------------------------------------------ render
function rowValue() {
  if (failed) return 'Unavailable';
  if (!listing) return '';
  const loaded = listing.presets.find(function (p) { return p.id === listing.loaded_id; });
  if (!loaded) return listing.presets.length ? 'None loaded' : 'None saved';
  return loaded.name + (listing.edited ? ' · edited' : '');
}

function renderList() {
  els.acPresetsValue.textContent = rowValue();
  els.acPresetList.innerHTML = '';
  const presets = listing ? listing.presets : [];
  presets.forEach(function (preset) {
    let chip = null;
    if (preset.id === listing.loaded_id) {
      chip = listing.edited ? chipEl('Edited', 'attention') : chipEl('Loaded', 'accent');
    }
    const row = rowEl({
      track: 'ac.preset-row',
      glyph: preset.automatic ? 'rotate-ccw' : 'sliders-horizontal',
      title: preset.name,
      // Short enough to stay whole beside the chip on a phone.
      meta: savedOn(preset) + ' · ' + count(preset.schedules, 'schedule'),
      chip: chip,
      chevron: true,
      onOpen: function () { openId = preset.id; showPage('preset'); },
    });
    row.dataset.presetId = preset.id;
    els.acPresetList.appendChild(row);
  });
  els.acPresetNote.hidden = presets.length > 0;
  els.acPresetNote.textContent = failed
    ? 'The presets could not be read.'
    : 'No presets yet. Save the settings in use as the first one.';
  els.acPresetAdd.disabled = !listing;
  els.acPresetImport.disabled = !listing;
}

function renderPreset() {
  const preset = openPreset();
  if (!preset) return;
  els.acPresetName.value = preset.name;
  els.acPresetNameRow.hidden = preset.automatic;
  els.acPresetDescription.value = preset.description || '';
  els.acPresetDescriptionRow.hidden = preset.automatic;
  els.acPresetReplaceRow.hidden = preset.automatic;
  els.acPresetFacts.textContent = preset.automatic
    ? 'The settings the last load replaced. Loading this copy undoes that load.'
    : 'Saved ' + savedOn(preset) + ': ' + count(preset.units, 'unit') + ', ' +
      count(preset.schedules, 'schedule') + ' switched on.';
}

function showPage(name) {
  const preset = openPreset();
  const presetName = preset ? preset.name : '';
  const titles = {
    main: 'Presets', preset: presetName, new: 'New preset', confirm: 'Load ' + presetName,
  };
  els.acPresetsDialog.querySelectorAll('.unit-sheet-page').forEach(function (page) {
    page.hidden = page.dataset.page !== name;
  });
  els.acPresetsDialog.dataset.page = name;
  els.acPresetsTitle.textContent = titles[name];
  els.acPresetsBack.hidden = name === 'main';
  // A page with its own commit is the one place Done would be a second primary.
  els.acPresetsDone.hidden = name === 'new' || name === 'confirm';
  els.acPresetNewSave.hidden = name !== 'new';
  els.acPresetLoad.hidden = name !== 'confirm';
  if (name === 'preset') renderPreset();
  if (name === 'new') {
    els.acPresetNewName.value = '';
    els.acPresetNewName.focus();
  } else if (name !== 'main') {
    els.acPresetsBack.focus();
  }
}

function goBack() {
  const fromRow = els.acPresetsDialog.dataset.page === 'preset' ? openId : null;
  if (els.acPresetsDialog.dataset.page === 'confirm') { showPage('preset'); return; }
  showPage('main');
  const row = fromRow && els.acPresetList.querySelector('[data-preset-id="' + fromRow + '"] .action-row-main');
  if (row) row.focus();
}

// ------------------------------------------------------------ read and write
export async function loadAcPresets() {
  try {
    listing = await jsonApi(ENDPOINT);
    failed = false;
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    listing = null;
    failed = true;
  }
  renderList();
}

// One write at a time; the reply is the new listing. True when it was saved.
async function send(url, method, body, done, failure, reason) {
  if (busy) return false;
  busy = true;
  try {
    listing = await jsonApi(url, {
      method: method,
      headers: { 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined,
    });
    renderList();
    notify(done, 'success');
    return true;
  } catch (exc) {
    reportFailure(exc, failure, reason);
    return false;
  } finally {
    busy = false;
  }
}

async function saveNew() {
  const name = els.acPresetNewName.value.trim();
  if (!name) { notify('Give the preset a name', 'error'); els.acPresetNewName.focus(); return; }
  if (await send(ENDPOINT, 'POST', { name: name }, 'Preset saved', 'Not saved')) showPage('main');
}

async function rename() {
  const preset = openPreset();
  const name = els.acPresetName.value.trim();
  if (!preset || !name || name === preset.name) { renderPreset(); return; }
  await send(presetUrl(preset.id), 'PUT', { name: name }, 'Name saved', 'Not renamed');
  if (els.acPresetsDialog.dataset.page === 'preset') showPage('preset');
}

async function describe() {
  const preset = openPreset();
  const description = els.acPresetDescription.value.trim();
  if (!preset || description === (preset.description || '')) { renderPreset(); return; }
  await send(presetUrl(preset.id), 'PUT', { description: description },
    description ? 'Description saved' : 'Description cleared', 'Not saved');
  if (els.acPresetsDialog.dataset.page === 'preset') showPage('preset');
}

async function replaceWithCurrent() {
  const preset = openPreset();
  if (!preset) return;
  const yes = await confirmAction({
    title: 'Replace ' + preset.name + '?',
    message: 'It will hold the settings in use now. What it holds today is not kept.',
    okLabel: 'Replace',
    danger: true,
  });
  if (!yes) return;
  await send(presetUrl(preset.id), 'PUT', { from_current: true }, 'Preset replaced', 'Not replaced');
  renderPreset();
}

async function remove() {
  const preset = openPreset();
  if (!preset) return;
  const yes = await confirmAction({
    title: 'Delete ' + preset.name + '?',
    message: 'The settings in use do not change.',
    okLabel: 'Delete',
    danger: true,
  });
  if (yes && await send(presetUrl(preset.id), 'DELETE', null, 'Preset deleted', 'Not deleted')) {
    showPage('main');
  }
}

async function importFile() {
  const file = els.acPresetFile.files[0];
  els.acPresetFile.value = '';  // so choosing the same file again asks again
  if (!file) return;
  let settings;
  try {
    settings = JSON.parse(await file.text());
  } catch (_exc) {
    notify('Not imported: ' + file.name + ' is not a settings file', 'error');
    return;
  }
  const label = (settings && settings.label) || file.name.replace(/\.json$/i, '');
  const name = String(label).slice(0, MAX_NAME);
  // The server names the bad field, which the page keeps to the console.
  const description = settings && typeof settings.description === 'string'
    ? settings.description.slice(0, MAX_DESCRIPTION) : undefined;
  await send(ENDPOINT, 'POST', { name: name, description: description, settings: settings },
    'Preset imported', 'Not imported',
    'the name is taken, or the file holds something this app does not accept');
}

async function download() {
  const preset = openPreset();
  if (!preset) return;
  try {
    const body = await jsonApi(presetUrl(preset.id));
    const url = URL.createObjectURL(
      new Blob([JSON.stringify(body, null, 1)], { type: 'application/json' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = preset.name + '.json';
    link.click();
    setTimeout(function () { URL.revokeObjectURL(url); }, 10_000);
  } catch (exc) {
    reportFailure(exc, 'Not downloaded');
  }
}

// -------------------------------------------------------------------- load
function switchWords(item) {
  const mode = item.operation_mode ? modeLabel(item.operation_mode) : '';
  if (item.action === 'off') return 'Turns off';
  if (item.action === 'mode') return 'Changes to ' + mode;
  return 'Turns on' + (mode ? ' · ' + mode : '');
}

async function askLoad() {
  const preset = openPreset();
  if (!preset) return;
  els.acPresetSwitches.innerHTML = '';
  els.acPresetConfirmNote.textContent = 'Checking what each unit is doing…';
  els.acPresetLoad.disabled = true;
  showPage('confirm');
  let plan;
  try {
    plan = await jsonApi(presetUrl(preset.id, '/switches'), { timeoutMs: LOAD_TIMEOUT_MS });
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    els.acPresetConfirmNote.textContent =
      'The units could not be read, so what would switch is unknown. Go back and try again.';
    return;
  }
  if (openId !== preset.id || els.acPresetsDialog.dataset.page !== 'confirm') return;
  plan.switches.forEach(function (item) {
    els.acPresetSwitches.appendChild(rowEl({
      glyph: item.action === 'off' ? 'power' : 'zap',
      title: item.name,
      meta: switchWords(item),
    }));
  });
  let note = plan.switches.length ? 'These units switch now.' : 'No unit switches now.';
  if (!plan.engine_running) note = 'AC automation is off here, so no unit switches.';
  els.acPresetConfirmNote.textContent = note + ' Every rule and schedule is replaced by those of ' +
    preset.name + '. The settings in use are kept as a copy first.';
  els.acPresetLoad.disabled = false;
}

async function loadPreset() {
  const preset = openPreset();
  if (!preset || busy) return;
  busy = true;
  els.acPresetLoad.disabled = true;
  notify('Loading ' + preset.name + '…', 'pending');
  try {
    const result = await jsonApi(presetUrl(preset.id, '/load'), {
      method: 'POST', timeoutMs: LOAD_TIMEOUT_MS,
    });
    listing = result;
    renderList();
    showPage('main');
    const missed = result.switches.filter(function (item) { return item.failed; });
    if (missed.length) {
      notify('Loaded, but not switched: ' +
        missed.map(function (item) { return item.name; }).join(', '), 'error');
    } else {
      notify(preset.name + ' loaded', 'success');
    }
    if (afterLoad) afterLoad();
  } catch (exc) {
    els.acPresetLoad.disabled = false;
    if (exc && exc.status) {
      reportFailure(exc, 'Not loaded');
    } else if (!isAuthRequired(exc)) {
      // No answer is not a refusal: the load may have gone through.
      notify('No answer. Check below which preset is loaded.', 'error');
      showPage('main');
      loadAcPresets();
    }
  } finally {
    busy = false;
  }
}

/* Open the sheet on the load step of preset `id`: the day plan's Load hands
   over here, so a preset saved there is loaded exactly as from the list. */
export async function askPresetLoad(id) {
  if (!presetsSheet) return;
  openId = id;
  showPage('main');
  presetsSheet.open(els.acPresetsRow);
  await loadAcPresets();
  if (openPreset()) askLoad();
}

// ----------------------------------------------------------------- wire up
/* `onLoaded` runs after a load, so the caller re-reads the units. */
export function wireAcPresets(onLoaded) {
  if (!els.acPresetsDialog) return;
  afterLoad = onLoaded;
  presetsSheet = sheet(els.acPresetsDialog, {
    closeButton: els.acPresetsClose,
    doneButton: els.acPresetsDone,
    model: 'instant',
  });
  els.acPresetsRow.addEventListener('click', function () {
    openId = null;
    showPage('main');
    presetsSheet.open(els.acPresetsRow);
    loadAcPresets();
  });
  els.acPresetsBack.addEventListener('click', goBack);
  els.acPresetAdd.addEventListener('click', function () { showPage('new'); });
  els.acPresetNewSave.addEventListener('click', saveNew);
  els.acPresetNewName.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') { ev.preventDefault(); saveNew(); }
  });
  els.acPresetImport.addEventListener('click', function () { els.acPresetFile.click(); });
  els.acPresetFile.addEventListener('change', importFile);
  els.acPresetName.addEventListener('change', rename);
  els.acPresetName.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') { ev.preventDefault(); els.acPresetName.blur(); }
  });
  els.acPresetDescription.addEventListener('change', describe);
  els.acPresetAskLoad.addEventListener('click', askLoad);
  els.acPresetReplace.addEventListener('click', replaceWithCurrent);
  els.acPresetDownload.addEventListener('click', download);
  els.acPresetDelete.addEventListener('click', remove);
  els.acPresetLoad.addEventListener('click', loadPreset);
}
