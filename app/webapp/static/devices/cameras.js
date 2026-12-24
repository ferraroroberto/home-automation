/* Cameras group (Security tab) + detail, live-view, and zoom modals.
 *
 * Reads GET /api/cameras; each row (the shared row) leads with a
 * persisted last-snapshot thumbnail (or a camera glyph when there's none yet)
 * — tapping it zooms the last frame, tapping the row opens the detail sheet
 * which grabs a FRESH snapshot (that becomes the new persisted last frame).
 * Live opens the full-screen view. The full-screen view
 * streams MJPEG via <img src=…/stream>; it and the thumbnails/zoom authenticate with the
 * short-lived scoped camera cookie, since an <img> can't carry a header.
 *
 * PTZ has two modes: 'step' (one click = one fixed nudge, precise)
 * and 'hold' (press-and-hold continuous move). Cameras that support it also get
 * saved position presets and manual pan/tilt/zoom coordinate entry — both
 * capability-gated, so hardware without them simply doesn't show the controls.
 */

'use strict';

import { els, state, toast, readToken } from '../shared/state.js';
import { api, jsonApi, isAuthRequired, reportActionFailure } from '../shared/api.js';
import { staleReadingNote } from '../shared/format.js';
import { confirmAction } from '../widgets/confirm.js';
import { emptyStateEl } from '../widgets/empty-state.js';
import { icon } from '../_vendored/shell/icons/icons.js';
import { chipEl } from '../widgets/chip.js';
import { createTabLoader, createViewState, ViewState } from '../shared/view-state.js';
import { sheet } from '../widgets/sheet.js';
import { detailModal } from '../widgets/detail-modal.js';
import { rowEl } from '../widgets/row.js';

let snapshotUrl = null;   // objectURL for the detail-modal snapshot (revoked on replace)
let liveRecording = false;
const camerasView = createViewState();
// Cache-bust token per camera for the persisted thumbnail. Seeded once per page
// load (so a tab visit shows the current file) and bumped whenever we grab a
// fresh frame (so the thumbnail updates immediately after open/screenshot).
const snapVersions = {};
const pageNonce = Date.now();

// Short-lived scoped camera cookie: POST /api/cameras/stream-token sets it, so neither
// the bearer nor the scoped token lands in an <img src> URL, history or server logs.
let _camToken = null;
let _camTokenExpiry = 0;

async function _ensureCameraToken() {
  // When no long-lived auth is configured the middleware is open to all — no
  // scoped token is needed and the endpoint would return an empty one anyway.
  if (!readToken()) return;
  if (_camToken && Date.now() < _camTokenExpiry) return;
  try {
    const body = await jsonApi('/api/cameras/stream-token', { method: 'POST' });
    _camToken = body.token || '';
    // Refresh 5 s before expiry so URLs constructed just before the deadline
    // are still valid when they reach the server.
    _camTokenExpiry = body.expires_in > 0
      ? Date.now() + (body.expires_in - 5) * 1000
      : 0;
  } catch (_) {
    _camToken = '';
    _camTokenExpiry = 0;
  }
}

function cameraLabel(cam) {
  return cam.display_name || cam.id;
}

function cameraById(id) {
  return (state.cameras || []).find(function (c) { return c.id === id; }) || null;
}

function cameraStatus(cam) {
  if (!cam.reachable) return 'Offline';
  const parts = [cam.model || 'Camera'];
  if (cam.recording) parts.push('Recording');
  return parts.join(' · ');
}

// The row's exception chip: a reachable camera is normal and its model
// is detail-sheet information, so the row shows only offline or recording.
function cameraChip(cam) {
  if (!cam.reachable) return chipEl('Offline', 'attention');
  if (cam.recording) return chipEl('Recording', 'accent');
  return null;
}

function showCamerasState(message, retry) {
  const options = retry ? {
    actionLabel: 'Retry',
    onAction: function () { loadCameras(); },
  } : null;
  els.camerasList.appendChild(emptyStateEl('camera', message, options));
}

function thumbUrl(cameraId) {
  const v = snapVersions[cameraId] || pageNonce;
  return '/api/cameras/' + encodeURIComponent(cameraId) + '/last_snapshot' +
    '?v=' + v;
}

// A fresh frame was just persisted → bust the thumbnail cache and re-render.
// The scoped token lives 60 s, so refresh it before the rebuilt thumbnail URL uses it.
async function bumpSnapshot(cameraId) {
  snapVersions[cameraId] = Date.now();
  await _ensureCameraToken();
  renderCameras();
}

const CAMERA_GLYPH = '<svg class="icon" aria-hidden="true"><use href="#i-camera"></use></svg>';

function buildThumb(cam) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'icon-button camera-thumb';
  btn.dataset.track = 'camera.thumb';
  btn.setAttribute('aria-label', 'Zoom last snapshot ' + cameraLabel(cam));
  if (cam.reachable) {
    const img = document.createElement('img');
    img.className = 'camera-thumb-img';
    img.alt = '';
    img.loading = 'lazy';
    img.src = thumbUrl(cam.id);
    // No persisted frame yet (404) → fall back to the camera glyph.
    img.addEventListener('error', function () {
      btn.classList.add('is-empty');
      btn.innerHTML = CAMERA_GLYPH;
    });
    btn.appendChild(img);
  } else {
    btn.classList.add('is-empty');
    btn.innerHTML = CAMERA_GLYPH;
  }
  btn.addEventListener('click', function () { openZoom(cam.id); });
  return btn;
}

function renderCameras() {
  els.camerasList.innerHTML = '';
  els.camerasList.dataset.state = camerasView.state;
  els.camerasList.setAttribute(
    'aria-busy',
    camerasView.state === ViewState.LOADING ? 'true' : 'false'
  );
  const cameras = state.cameras || [];
  if (!cameras.length) {
    if (camerasView.state === ViewState.LOADING) {
      showCamerasState('Reading cameras…', false);
      els.camerasNote.hidden = true;
    } else if (camerasView.state === ViewState.ERROR) {
      showCamerasState('Cameras unavailable', true);
      els.camerasNote.hidden = false;
      els.camerasNote.textContent =
        'Live camera data is unavailable. Check the camera connection, then retry.';
    } else {
      showCamerasState('No cameras configured', false);
      els.camerasNote.hidden = true;
    }
    return;
  }
  if (camerasView.state === ViewState.STALE) {
    els.camerasNote.hidden = false;
    els.camerasNote.textContent = camerasView.lastUpdatedLabel() + ' · live data unavailable';
  } else {
    els.camerasNote.hidden = !state.camerasStaleNote;
    els.camerasNote.textContent = state.camerasStaleNote;
  }
  const list = document.createElement('ul');
  list.className = 'action-rows';
  cameras.forEach(function (cam) { list.appendChild(cameraRow(cam)); });
  els.camerasList.appendChild(list);
}

// One camera on the shared row (row.js): the last-frame thumbnail leads
// and zooms on its own; the row opens the camera sheet (a fresh frame, name,
// live view); Live is the row's one verb.
function cameraRow(cam) {
  let live = null;
  if (cam.reachable) {
    live = document.createElement('button');
    live.type = 'button';
    live.className = 'icon-button action-row-verb camera-row-live';
    live.dataset.track = 'camera.live';
    live.title = 'Live view';
    live.setAttribute('aria-label', 'Live view ' + cameraLabel(cam));
    live.innerHTML = icon('video');
    live.addEventListener('click', function () {
      state.selectedCameraId = cam.id;
      openLiveView(cam.id);
    });
  }
  const row = rowEl({
    track: 'camera.row',
    className: 'camera-row ' + (cam.reachable ? 'is-online' : 'is-offline'),
    lead: buildThumb(cam),
    title: cameraLabel(cam),
    chip: cameraChip(cam),
    openLabel: cameraLabel(cam) + ': details',
    onOpen: function (btn) { openCameraDetail(cam.id, btn); },
    chevron: !live,
    trail: live,
  });
  row.dataset.cameraId = cam.id;
  return row;
}

// The list is read on tab open, not polled: a stale answer started a server-side
// refresh, so read once more to pick it up. Once only, so a camera source that
// stays stale isn't polled.
const STALE_REREAD_MS = 6000;
let staleReread = false;

function noteStaleness(snapshot) {
  state.camerasStaleNote = staleReadingNote(snapshot);
  if (!state.camerasStaleNote) {
    staleReread = false;
  } else if (!staleReread) {
    staleReread = true;
    setTimeout(function () { loadCameras(); }, STALE_REREAD_MS);
  }
}

// Live-only, unlike the other polled tabs: cameras never saves or restores
// a snapshot (`persistSnapshot: false`) — a stale camera list has nothing
// useful to show offline.
const camerasLoader = createTabLoader({
  url: '/api/cameras',
  scope: 'cameras',
  label: 'cameras',
  view: camerasView,
  hasData: function () { return (state.cameras || []).length > 0; },
  apply: function (body) {
    state.cameras = (body && body.cameras) || [];
    noteStaleness(body && body.snapshot);
    return state.cameras.length > 0;
  },
  render: renderCameras,
  beforeFetch: _ensureCameraToken,
  persistSnapshot: false,
});

export const loadCameras = camerasLoader.load;

// --- snapshot zoom (the persisted last frame, full size) --------------------
const zoomSheet = sheet(els.cameraZoomDialog, {
  model: 'instant',
  closeButton: els.cameraZoomClose,
  onClose: function () {
    els.cameraZoomImg.onerror = null;
    els.cameraZoomImg.removeAttribute('src');
  },
});

async function openZoom(cameraId) {
  const cam = cameraById(cameraId);
  if (!cam) return;
  await _ensureCameraToken();
  els.cameraZoomName.textContent = cameraLabel(cam);
  els.cameraZoomImg.onerror = function () {
    zoomSheet.close();
    toast('No snapshot yet — open the camera to capture one.', 'warning');
  };
  els.cameraZoomImg.src = thumbUrl(cameraId);
  zoomSheet.open();
}

// --- detail snapshot (blob → objectURL; <img> can't send the bearer header) -
async function loadSnapshotInto(imgEl, cameraId) {
  imgEl.removeAttribute('src');
  imgEl.classList.add('is-loading');
  imgEl.hidden = false;
  if (els.cameraSnapshotEmpty) els.cameraSnapshotEmpty.hidden = true;
  try {
    const res = await api('/api/cameras/' + encodeURIComponent(cameraId) + '/snapshot');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const blob = await res.blob();
    if (snapshotUrl) URL.revokeObjectURL(snapshotUrl);
    snapshotUrl = URL.createObjectURL(blob);
    imgEl.src = snapshotUrl;
    // The fresh frame was persisted server-side → refresh the list thumbnail.
    bumpSnapshot(cameraId);
  } catch (exc) {
    reportActionFailure(exc, 'Snapshot failed');
    // Styled placeholder instead of a raw broken-image box.
    imgEl.hidden = true;
    if (els.cameraSnapshotEmpty) els.cameraSnapshotEmpty.hidden = false;
  } finally {
    imgEl.classList.remove('is-loading');
  }
}

// The staged name edit rides the shared detailModal() shell. Closing
// does not clear state.selectedCameraId: the Live button closes this sheet and
// the live view's PTZ and record controls keep acting on that camera.
const cameraModal = detailModal({
  dialog: els.cameraDialog,
  closeButton: els.cameraDetailClose,
  // 'close' fires for the button, backdrop, AND the Esc key — revoke the
  // snapshot blob here so no path leaks it.
  onClose: function () {
    if (snapshotUrl) { URL.revokeObjectURL(snapshotUrl); snapshotUrl = null; }
  },
  saveButton: els.cameraSave,
  // A save re-renders the list, so the opener may be gone: find its replacement.
  fallbackFocus: function () {
    const id = state.selectedCameraId;
    return id && els.camerasList
      ? els.camerasList.querySelector('.camera-row[data-camera-id="' + CSS.escape(id) + '"] .action-row-main')
      : null;
  },
  getEntity: cameraById,
  populate: function (staged, cam) {
    els.cameraDetailName.textContent = cameraLabel(cam);
    els.cameraDetailStatus.textContent = cameraStatus(cam);
    els.cameraDisplayName.value = cam.display_name || '';
    els.cameraDisplayName.placeholder = cam.id;
    els.cameraLiveBtn.hidden = !cam.reachable;
    loadSnapshotInto(els.cameraSnapshot, cam.id);
  },
  buildOps: function (id) {
    const newName = els.cameraDisplayName.value.trim();
    return [jsonApi('/api/cameras/' + encodeURIComponent(id) + '/display_name', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ display_name: newName }),
    }).then(function () {
      state.cameras = (state.cameras || []).map(function (c) {
        return c.id === id ? Object.assign({}, c, { display_name: newName || null }) : c;
      });
    })];
  },
  afterSave: function (id) {
    els.cameraDetailName.textContent = cameraLabel(cameraById(id) || { id: id });
  },
  failedToast: 'Rename failed',
  render: renderCameras,
});

function openCameraDetail(cameraId, trigger) {
  if (!cameraById(cameraId)) return;
  state.selectedCameraId = cameraId;
  cameraModal.open(cameraId, trigger);
}

// --- full-screen live view ---------------------------------------------------
function streamUrl(cameraId) {
  return '/api/cameras/' + encodeURIComponent(cameraId) + '/stream';
}

function setRecButton(on) {
  liveRecording = on;
  els.cameraRecBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
}

// Closing by any path (×, backdrop, Esc) clears the <img> src, which
// disconnects the MJPEG stream so the server tears down ffmpeg (no leak).
const liveSheet = sheet(els.cameraLiveDialog, {
  model: 'instant',
  closeButton: els.cameraLiveClose,
  onClose: function () { els.cameraLiveImg.removeAttribute('src'); },
});

async function openLiveView(cameraId) {
  const cam = cameraById(cameraId);
  if (!cam) return;
  await _ensureCameraToken();
  els.cameraLiveName.textContent = cameraLabel(cam);
  els.cameraLiveImg.src = streamUrl(cameraId);
  setRecButton(!!cam.recording);
  applyPtzMode();
  // Presets show for native-preset OR absolute-capable cameras; manual
  // coordinates need absolute moves. Hide both for cameras without support.
  const presetsOk = !!(cam.ptz_presets || cam.ptz_absolute);
  els.cameraPresetsRow.hidden = !presetsOk;
  els.cameraCoordsRow.hidden = !cam.ptz_absolute;
  state.cameraPresets = [];
  renderPresets();
  if (presetsOk) loadPresets(cameraId);
  if (cam.ptz_absolute) refreshCoords();
  liveSheet.open();
}

// --- PTZ: Step · Hold mode + step/hold buttons -------------------------------
function applyPtzMode() {
  els.cameraPtzMode.querySelectorAll('.segmented-item').forEach(function (seg) {
    seg.setAttribute('aria-pressed', seg.dataset.ptzMode === state.cameraPtzMode ? 'true' : 'false');
  });
}

function pickPtzMode(ev) {
  const seg = ev.target.closest('.segmented-item');
  if (!seg || seg.dataset.ptzMode === state.cameraPtzMode) return;
  state.cameraPtzMode = seg.dataset.ptzMode;
  applyPtzMode();
}

async function ptz(action, payload) {
  const id = state.selectedCameraId;
  if (!id) return;
  try {
    await jsonApi('/api/cameras/' + encodeURIComponent(id) + '/ptz', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ action: action }, payload || {})),
    });
  } catch (exc) {
    reportActionFailure(exc, 'PTZ failed');
  }
}

// One handler covers both modes: in 'hold' the button drives a continuous move
// between pointerdown/up; in 'step' a click fires a single fixed nudge.
function bindPtzButton(btn, payload) {
  if (!btn) return;
  let holding = false;
  btn.addEventListener('pointerdown', function (ev) {
    if (state.cameraPtzMode !== 'hold') return;
    ev.preventDefault();
    if (holding) return;
    holding = true;
    ptz('start', payload);
  });
  const stop = function () {
    if (!holding) return;
    holding = false;
    ptz('stop', null);
  };
  btn.addEventListener('pointerup', stop);
  btn.addEventListener('pointerleave', stop);
  btn.addEventListener('pointercancel', stop);
  btn.addEventListener('click', function () {
    if (state.cameraPtzMode !== 'step') return;
    ptz('step', payload);
  });
}

// --- PTZ presets -------------------------------------------------------------
function renderPresets() {
  const list = els.cameraPresetsList;
  list.innerHTML = '';
  const presets = state.cameraPresets || [];
  if (!presets.length) {
    const empty = document.createElement('span');
    empty.className = 'camera-presets-empty muted';
    empty.textContent = 'None saved';
    list.appendChild(empty);
    return;
  }
  presets.forEach(function (p) {
    const chip = document.createElement('span');
    chip.className = 'camera-preset';
    const go = document.createElement('button');
    go.type = 'button';
    go.className = 'camera-preset-go';
    go.dataset.track = 'camera.preset-go';
    go.textContent = p.name || p.token;
    go.title = 'Recall ' + (p.name || p.token);
    go.addEventListener('click', function () { gotoPreset(p.token); });
    const rename = document.createElement('button');
    rename.type = 'button';
    rename.className = 'icon-button camera-preset-rename';
    rename.dataset.track = 'camera.preset-rename';
    rename.setAttribute('aria-label', 'Rename ' + (p.name || p.token));
    rename.innerHTML = icon('pencil');
    rename.addEventListener('click', function () { renamePreset(p.token, p.name || ''); });
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'icon-button danger camera-preset-del';
    del.dataset.track = 'camera.preset-delete';
    del.setAttribute('aria-label', 'Delete ' + (p.name || p.token));
    del.innerHTML = icon('x');
    del.addEventListener('click', function () { removePreset(p.token, p.name || p.token); });
    chip.appendChild(go);
    chip.appendChild(rename);
    chip.appendChild(del);
    list.appendChild(chip);
  });
}

// Preset-name prompt: a small styled <dialog>, same pattern as
// confirm.js's Promise<boolean>, replacing the one native window.prompt()
// this app otherwise had. Resolves the trimmed name, or null on cancel.
let presetNameResolver = null;
let presetNameResult = null;   // the saved name; stays null for a cancel

// Save, ×, backdrop and Esc all close the sheet; onClose settles the promise.
const presetNameSheet = sheet(els.cameraPresetNameDialog, {
  model: 'staged',
  closeButton: els.cameraPresetNameClose,
  onClose: function () {
    const resolve = presetNameResolver;
    const result = presetNameResult;
    presetNameResolver = null;
    presetNameResult = null;
    if (resolve) resolve(result);
  },
});

function promptPresetName(title, initial) {
  if (!els.cameraPresetNameDialog) return Promise.resolve(null);
  els.cameraPresetNameTitle.textContent = title;
  els.cameraPresetNameInput.value = initial || '';
  return new Promise(function (resolve) {
    presetNameResolver = resolve;
    presetNameSheet.open();
    els.cameraPresetNameInput.focus();
    els.cameraPresetNameInput.select();
  });
}

function onPresetNameSave() {
  presetNameResult = els.cameraPresetNameInput.value.trim();
  presetNameSheet.close();
}

async function loadPresets(cameraId) {
  try {
    const body = await jsonApi('/api/cameras/' + encodeURIComponent(cameraId) + '/presets');
    state.cameraPresets = (body && body.presets) || [];
    renderPresets();
  } catch (exc) {
    if (!isAuthRequired(exc)) {
      state.cameraPresets = [];
      renderPresets();
    }
  }
}

async function savePreset() {
  const id = state.selectedCameraId;
  if (!id) return;
  // Let the user name the preset so the chip is recognisable instead of an
  // anonymous "Position N". Cancel aborts; blank falls back to Position N.
  const fallback = 'Position ' + ((state.cameraPresets || []).length + 1);
  const entered = await promptPresetName('Name this preset', fallback);
  if (entered === null) return;
  const name = entered || fallback;
  try {
    await jsonApi('/api/cameras/' + encodeURIComponent(id) + '/presets', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: name }),
    });
    await loadPresets(id);
    toast('Saved ' + name, 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Save preset failed');
  }
}

// Rename via a local override (keeps the saved lens position — no re-save/move).
async function renamePreset(token, current) {
  const id = state.selectedCameraId;
  if (!id) return;
  const entered = await promptPresetName('Rename preset', current || '');
  if (entered === null) return;
  try {
    await jsonApi('/api/cameras/' + encodeURIComponent(id) + '/presets/' + encodeURIComponent(token) + '/name', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: entered }),
    });
    await loadPresets(id);
    toast('Renamed', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Rename failed');
  }
}

async function gotoPreset(token) {
  const id = state.selectedCameraId;
  if (!id) return;
  try {
    await jsonApi('/api/cameras/' + encodeURIComponent(id) + '/presets/' +
      encodeURIComponent(token) + '/goto', { method: 'POST' });
  } catch (exc) {
    reportActionFailure(exc, 'Recall failed');
  }
}

async function removePreset(token, name) {
  const id = state.selectedCameraId;
  if (!id) return;
  const ok = await confirmAction({
    title: 'Delete this preset?',
    message: 'The saved position "' + (name || token) + '" will be removed permanently.',
    okLabel: 'Delete',
    danger: true,
  });
  if (!ok) return;
  try {
    await jsonApi('/api/cameras/' + encodeURIComponent(id) + '/presets/' +
      encodeURIComponent(token), { method: 'DELETE' });
    await loadPresets(id);
  } catch (exc) {
    reportActionFailure(exc, 'Delete failed');
  }
}

// --- PTZ manual coordinates --------------------------------------------------
function setCoordHint(input, range) {
  if (range && range.length === 2) {
    input.placeholder = range[0] + '…' + range[1];
    input.min = range[0];
    input.max = range[1];
  }
}

async function refreshCoords() {
  const id = state.selectedCameraId;
  if (!id) return;
  try {
    const body = await jsonApi('/api/cameras/' + encodeURIComponent(id) + '/ptz/status');
    if (body.pan != null) els.cameraPanInput.value = Number(body.pan).toFixed(2);
    if (body.tilt != null) els.cameraTiltInput.value = Number(body.tilt).toFixed(2);
    if (body.zoom != null) els.cameraZoomInput.value = Number(body.zoom).toFixed(2);
    setCoordHint(els.cameraPanInput, body.pan_range);
    setCoordHint(els.cameraTiltInput, body.tilt_range);
    setCoordHint(els.cameraZoomInput, body.zoom_range);
  } catch (exc) {
    reportActionFailure(exc, 'Read position failed');
  }
}

async function gotoCoords() {
  const id = state.selectedCameraId;
  if (!id) return;
  const pan = parseFloat(els.cameraPanInput.value);
  const tilt = parseFloat(els.cameraTiltInput.value);
  if (Number.isNaN(pan) || Number.isNaN(tilt)) {
    toast('Enter a pan and tilt value', 'warning');
    return;
  }
  const zoomRaw = els.cameraZoomInput.value;
  const payload = { pan: pan, tilt: tilt };
  if (zoomRaw !== '' && !Number.isNaN(parseFloat(zoomRaw))) payload.zoom = parseFloat(zoomRaw);
  try {
    await jsonApi('/api/cameras/' + encodeURIComponent(id) + '/ptz/absolute', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  } catch (exc) {
    reportActionFailure(exc, 'Move failed');
  }
}

// --- snapshot download + record toggle (live view) --------------------------
async function downloadSnapshot() {
  const id = state.selectedCameraId;
  if (!id) return;
  try {
    const res = await api('/api/cameras/' + encodeURIComponent(id) + '/snapshot');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = id + '-' + Date.now() + '.jpg';
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    bumpSnapshot(id);   // the grab was persisted as the new last frame
    toast('Screenshot saved', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Screenshot failed');
  }
}

async function toggleRecord() {
  const id = state.selectedCameraId;
  if (!id) return;
  const next = !liveRecording;
  try {
    const body = await jsonApi('/api/cameras/' + encodeURIComponent(id) + '/record', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: next ? 'start' : 'stop' }),
    });
    setRecButton(next);
    state.cameras = (state.cameras || []).map(function (c) {
      return c.id === id ? Object.assign({}, c, { recording: next }) : c;
    });
    renderCameras();
    toast(next ? ('Recording to ' + (body.file || 'a new file')) : 'Recording saved', 'success');
  } catch (exc) {
    reportActionFailure(exc, 'Recording failed');
  }
}

export function wireCameras() {
  if (!els.cameraDialog) return;
  els.cameraDisplayName.addEventListener('input', cameraModal.markDirty);
  if (els.cameraSave) els.cameraSave.addEventListener('click', cameraModal.save);
  els.cameraDisplayName.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') { ev.preventDefault(); cameraModal.save(); }
  });
  els.cameraLiveBtn.addEventListener('click', function () {
    cameraModal.close();
    if (state.selectedCameraId) openLiveView(state.selectedCameraId);
  });

  // Zoom lightbox (last persisted frame).
  bindPtzButton(els.cameraPtzUp, { direction: 'up' });
  bindPtzButton(els.cameraPtzDown, { direction: 'down' });
  bindPtzButton(els.cameraPtzLeft, { direction: 'left' });
  bindPtzButton(els.cameraPtzRight, { direction: 'right' });
  bindPtzButton(els.cameraZoomIn, { zoom: 'in' });
  bindPtzButton(els.cameraZoomOut, { zoom: 'out' });
  els.cameraPtzMode.addEventListener('click', pickPtzMode);
  els.cameraPresetSave.addEventListener('click', savePreset);
  if (els.cameraPresetNameDialog) {
    els.cameraPresetNameSave.addEventListener('click', onPresetNameSave);
    els.cameraPresetNameInput.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') { ev.preventDefault(); onPresetNameSave(); }
    });
  }
  els.cameraCoordsRefresh.addEventListener('click', refreshCoords);
  els.cameraCoordsGo.addEventListener('click', gotoCoords);
  els.cameraSnapBtn.addEventListener('click', downloadSnapshot);
  els.cameraRecBtn.addEventListener('click', toggleRecord);
  applyPtzMode();
}

export function onCamerasTab(tab) {
  if (tab === 'security') loadCameras();
}
