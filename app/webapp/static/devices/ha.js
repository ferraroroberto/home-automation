/* Home Assistant voice: the Devices tab's Home Assistant group.
 *
 * Beside the VM row (vm.js), two rows open sheets: Voice satellites (HA-owned
 * room names, satellite state/volume and per-room push-to-talk) and Recent
 * interactions (recent Assist interactions). The rows' meta lines come from
 * one read on entering the tab; the read repeats only while a sheet is open.
 * Dictation mirrors App Launcher's proven flow: one-second MediaRecorder chunks,
 * ordered proxy uploads to Voice Transcriber, live SSE partials, then canonical
 * finish + assist_satellite.announce. Only one mic may record at a time.
 */

'use strict';

import { api, jsonApi, isAuthRequired } from '../shared/api.js';
import { icon } from '../_vendored/shell/icons/icons.js';
import { createPoller } from '../shared/poll.js';
import { els, state, toast } from '../shared/state.js';
import { esc, friendlyError, staleReadingNote } from '../shared/format.js';
import { chipHtml } from '../widgets/chip.js';
import { sheet } from '../widgets/sheet.js';
import { attachRecWave, createLevelSource } from '../_vendored/controls/rec-wave/rec-wave.js';

const POLL_MS = 15_000;
const CHUNK_MS = 1_000;
const MAX_QUEUED_CHUNKS = 8;

let activeTab = state.tab;
let activeDictation = null;
let haViewState = 'idle';

function pickAudioMime() {
  const candidates = [
    'audio/webm;codecs=opus', 'audio/webm',
    'audio/mp4;codecs=mp4a.40.2', 'audio/mp4',
  ];
  if (!window.MediaRecorder || !MediaRecorder.isTypeSupported) return '';
  for (const mime of candidates) {
    if (MediaRecorder.isTypeSupported(mime)) return mime;
  }
  return '';
}

function fmtVolume(value) {
  if (value == null || Number.isNaN(Number(value))) return 'Volume —';
  return 'Volume ' + Math.round(Number(value) * 100) + '%';
}

function fmtInteractionTime(value) {
  if (!value) return '';
  const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function renderInteractions(rows) {
  els.haInteractionsList.innerHTML = '';
  els.haInteractionsCard.hidden = rows.length === 0;
  if (els.haInteractionsMeta) {
    const latest = rows.length ? fmtInteractionTime(rows[0].timestamp) : '';
    els.haInteractionsMeta.textContent = rows.length + (latest ? ' · last ' + latest : '');
  }
  for (const interaction of rows) {
    const item = document.createElement('div');
    item.className = 'ha-interaction-row';
    const title = interaction.room || interaction.satellite_id || 'Home Assistant';
    const transcript = interaction.transcript || 'No transcript';
    const response = interaction.spoken_response || '';
    item.innerHTML =
      '<div class="ha-interaction-main">' +
      '  <span class="ha-interaction-room">' + esc(title) + '</span>' +
      '  <span class="muted small">' + esc(fmtInteractionTime(interaction.timestamp)) + '</span>' +
      '</div>' +
      '<p class="ha-interaction-text"></p>' +
      (response && response !== transcript ? '<p class="ha-interaction-response muted small"></p>' : '') +
      '<p class="ha-interaction-meta muted small"></p>';
    item.querySelector('.ha-interaction-text').textContent = transcript;
    const responseEl = item.querySelector('.ha-interaction-response');
    if (responseEl) responseEl.textContent = 'Response: ' + response;
    item.querySelector('.ha-interaction-meta').textContent =
      [interaction.intent_kind, interaction.intent, interaction.action].filter(Boolean).join(' · ');
    els.haInteractionsList.appendChild(item);
  }
}

// The button's face: icon plus a visible word (push-to-talk is the
// row's main action, so it is never icon-only).
function micFace(iconName, word) {
  // The glyph sits in its own span: rec-wave takes that host over while recording.
  return '<span class="ha-mic-glyph">' + icon(iconName) + '</span><span class="ha-mic-label">' + word + '</span>';
}

function micButtonHtml(satellite) {
  const transcriberReady = !!(state.ha && state.ha.voice_transcriber);
  const disabled = !satellite.online || !window.MediaRecorder || !transcriberReady;
  const reason = !satellite.online
    ? 'Satellite offline'
    : (!transcriberReady
        ? 'Voice Transcriber is not configured'
        : (!window.MediaRecorder ? 'Microphone unsupported' : ''));
  // The accessible name starts with the visible word ("Talk"), and the reason
  // a disabled button cannot be used rides along after it.
  const label = 'Talk in ' + satellite.room + (reason ? ' (' + reason + ')' : '');
  return '<button type="button" class="ha-mic-btn" data-entity="' + esc(satellite.entity_id) + '"' +
    (disabled ? ' disabled' : '') + ' aria-pressed="false" aria-label="' + esc(label) +
    '" title="' + esc(label) + '">' + micFace('mic', 'Talk') + '</button>';
}

// A satellite's status chip, exceptions only: idle is the normal
// state and shows none; listening, processing or responding is work in
// progress (accent); offline needs you (attention).
function satelliteChipHtml(satellite) {
  if (!satellite.online) return chipHtml('Offline', 'attention', 'ha-satellite-state');
  const st = String(satellite.state || '');
  if (!st || st === 'idle') return '';
  return chipHtml(st.charAt(0).toUpperCase() + st.slice(1).replace(/_/g, ' '), 'accent', 'ha-satellite-state');
}

// The Voice satellites row's meta: how many are online, in words.
function renderSatellitesMeta(rows) {
  if (!els.haSatellitesMeta || !els.haSatellitesTail) return;
  let words = '';
  let tail = '';
  if (haViewState === 'loading') words = 'Reading…';
  else if (haViewState === 'error') words = 'Unavailable';
  else if (!rows.length) words = 'None found';
  else {
    const online = rows.filter(function (s) { return s.online; }).length;
    tail = online === rows.length
      ? online + ' online'
      : online + ' of ' + rows.length + ' online';
    if (state.haStaleNote) words = 'Older reading';
  }
  els.haSatellitesMeta.textContent = words;
  els.haSatellitesTail.textContent = tail;
}

function renderSatellites(rows) {
  els.haSatellitesList.innerHTML = '';
  renderSatellitesMeta(rows);
  els.haSatellitesNote.hidden = rows.length > 0 && !state.haStaleNote;
  if (rows.length && state.haStaleNote) els.haSatellitesNote.textContent = state.haStaleNote;
  if (!rows.length) {
    els.haSatellitesNote.textContent = haViewState === 'error'
      ? 'Home Assistant is offline or unavailable.'
      : 'No Assist satellites found in Home Assistant.';
    return;
  }
  for (const satellite of rows) {
    const row = document.createElement('div');
    row.className = 'ha-satellite-row' + (satellite.online ? '' : ' is-offline');
    row.dataset.entity = satellite.entity_id;
    row.innerHTML =
      '<div class="ha-satellite-copy">' +
      '  <div class="ha-satellite-title"><strong>' + esc(satellite.room) + '</strong>' +
      satelliteChipHtml(satellite) + '</div>' +
      '  <div class="muted small">' + esc(satellite.name) + ' · ' + esc(fmtVolume(satellite.volume)) + '</div>' +
      '  <p class="ha-live-transcript muted small" aria-live="polite"></p>' +
      '</div>' + micButtonHtml(satellite);
    const button = row.querySelector('.ha-mic-btn');
    if (button && !button.disabled) {
      button.addEventListener('click', function () { toggleDictation(satellite, row, button); });
    }
    els.haSatellitesList.appendChild(row);
  }
}

function renderHa() {
  const data = state.ha || { satellites: [], interactions: [] };
  // A live dictation owns detached references to one row's button/transcript
  // (toggleDictation); rebuilding the list out from under it orphans those
  // references — the row looks reset to "Talk" but nothing is actually
  // listening. Skip the rebuild until teardownDictation clears the flag.
  if (!activeDictation) renderSatellites(data.satellites || []);
  renderInteractions(data.interactions || []);
}

async function loadHa() {
  if (activeTab !== 'iot') return;
  if (!state.ha) {
    haViewState = 'loading';
    renderSatellitesMeta([]);
    els.haSatellitesNote.hidden = false;
    els.haSatellitesNote.textContent = 'Reading Home Assistant rooms…';
  }
  try {
    state.ha = await jsonApi('/api/ha');
    haViewState = 'ready';
    // The server answers from memory and says when that reading is old;
    // come back once for the read it started behind this answer (no loop).
    state.haStaleNote = staleReadingNote(state.ha.snapshot);
    if (state.haStaleNote) scheduleHaCatchUp();
    renderHa();
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    haViewState = 'error';
    renderSatellites([]);
    toast(friendlyError(exc, 'Home Assistant unavailable'), 'error');
  }
}

const schedule = createPoller(loadHa);

// A stale answer means the server just started the ~8 s Home Assistant read
// behind it; one follow-up after it lands picks the fresh reading up even when
// no sheet is open to poll. That read is already in flight, so the follow-up
// costs Home Assistant nothing.
const HA_CATCH_UP_MS = 9_000;
let haCatchUp = null;

function scheduleHaCatchUp() {
  if (haCatchUp) return;
  haCatchUp = setTimeout(function () {
    haCatchUp = null;
    loadHa();
  }, HA_CATCH_UP_MS);
}

// Both sheets are the instant sheet shell (sheet.js): nothing to save, Done
// closes. Closing the satellites sheet ends a recording in progress.
const satellitesSheet = sheet(els.haSatellitesSheet, {
  model: 'instant',
  closeButton: els.haSatellitesSheetClose,
  doneButton: els.haSatellitesSheetDone,
  onClose: function () {
    if (activeDictation) activeDictation.stop();
    updatePolling();
  },
});
const interactionsSheet = sheet(els.haInteractionsSheet, {
  model: 'instant',
  closeButton: els.haInteractionsSheetClose,
  doneButton: els.haInteractionsSheetDone,
  onClose: function () { updatePolling(); },
});

function sheetOpen() {
  return satellitesSheet.isOpen() || interactionsSheet.isOpen();
}

function updatePolling() {
  schedule(activeTab === 'iot' && sheetOpen() ? POLL_MS : 0);
}

export function onHaTab(tab) {
  activeTab = tab;
  if (tab === 'iot') loadHa();  // one read on entry: the rows' meta lines
  updatePolling();
}

export function wireHa() {
  if (els.haSatellitesOpen) {
    els.haSatellitesOpen.addEventListener('click', function () {
      satellitesSheet.open(els.haSatellitesOpen);
      loadHa();
      updatePolling();
    });
  }
  if (els.haInteractionsOpen) {
    els.haInteractionsOpen.addEventListener('click', function () {
      interactionsSheet.open(els.haInteractionsOpen);
      updatePolling();
    });
  }
}


async function announceFinal(satellite, transcript, transcriptEl) {
  const text = String(transcript || '').trim();
  if (!text) {
    transcriptEl.textContent = 'Nothing heard — silent recording.';
    toast('Nothing heard — silent recording', 'error');
    return;
  }
  transcriptEl.textContent = text + ' · Sending to ' + satellite.room + '…';
  await jsonApi('/api/ha/satellites/' + encodeURIComponent(satellite.entity_id) + '/announce', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text: text }),
  });
  transcriptEl.textContent = text + ' · Announced';
  toast('Announced in ' + satellite.room, 'success');
  // Reflect the successful interaction immediately without re-rendering the
  // satellite row (which would erase the visible final transcript). The next
  // 15-second poll replaces this optimistic row with SQLite's canonical event.
  if (state.ha) {
    state.ha.interactions = state.ha.interactions || [];
    state.ha.interactions.unshift({
      timestamp: new Date().toISOString(),
      room: satellite.room,
      satellite_id: satellite.entity_id,
      transcript: text,
      intent_kind: 'direct',
      intent: 'assist_satellite.announce',
      action: 'assist_satellite.announce',
      spoken_response: text,
    });
    renderInteractions(state.ha.interactions.slice(0, 12));
  }
}

/* Ordered upload queue for one streaming dictation session.
 *
 * MediaRecorder fires `dataavailable` every CHUNK_MS no matter how fast the
 * proxy accepts uploads, so chunks are parked here and pushed by a single
 * in-flight async loop: `drain()` returns the running promise instead of
 * starting a second one, which is what keeps the POSTs strictly ordered.
 * Rejects on the first non-OK response; the caller decides whether that ends
 * the recording.
 */
function createChunkQueue(sessionId) {
  const url = '/api/ha/transcribe/sessions/' + encodeURIComponent(sessionId) + '/chunk';
  const pending = [];
  let draining = null;

  function drain() {
    if (draining) return draining;
    draining = (async function () {
      try {
        while (pending.length) {
          const blob = pending.shift();
          const response = await api(url, { method: 'POST', body: blob, timeoutMs: 30_000 });
          if (!response.ok) throw new Error('Audio stream failed (HTTP ' + response.status + ')');
        }
      } finally {
        draining = null;
      }
    })();
    return draining;
  }

  return {
    sessionId: sessionId,
    size: function () { return pending.length; },
    push: function (blob) { pending.push(blob); },
    clear: function () { pending.length = 0; },
    drain: drain,
  };
}

/* The two mutually exclusive finish paths, picked by whether a streaming
 * session was created: flush the queue and ask the session for its canonical
 * transcript, or upload the whole buffered recording in one multipart POST.
 * Returns the transcription result object (or null on an unparseable body).
 */
async function transcribeFinal(chunks, buffered, mimeType) {
  if (chunks) {
    await chunks.drain();
    return jsonApi(
      '/api/ha/transcribe/sessions/' + encodeURIComponent(chunks.sessionId) + '/finish',
      { method: 'POST', timeoutMs: 90_000 }
    );
  }
  const blob = new Blob(buffered, { type: mimeType || 'audio/webm' });
  const form = new FormData();
  form.append('file', blob, 'recording.' + (blob.type.indexOf('mp4') >= 0 ? 'mp4' : 'webm'));
  const response = await api('/api/ha/transcribe', { method: 'POST', body: form, timeoutMs: 90_000 });
  const result = await response.json().catch(function () { return null; });
  if (!response.ok) throw new Error((result && result.detail) || 'Transcription failed');
  return result;
}

function showMicRecording(button, satellite) {
  button.classList.add('recording');
  button.setAttribute('aria-pressed', 'true');
  button.setAttribute('aria-label', 'Stop talking in ' + satellite.room);
  button.innerHTML = micFace('square', 'Stop');
}

// Recording has ended but the transcript is still in flight — the button goes
// back to its mic face and stays disabled so a second take cannot start.
function showMicTranscribing(button) {
  button.classList.remove('recording');
  button.setAttribute('aria-pressed', 'false');
  button.innerHTML = micFace('mic', 'Talk');
  button.disabled = true;
}

// Release everything one dictation owned, whether it ended cleanly or threw.
function teardownDictation(button, satellite, eventSource, chunks, buffered) {
  if (eventSource) eventSource.close();
  if (chunks) chunks.clear();
  buffered.length = 0;
  activeDictation = null;
  button.disabled = !satellite.online;
}

// Ask for the microphone and wrap it in a MediaRecorder. Toasts the reason and
// returns null when either step fails, so the caller only has to bail out.
async function openRecorder() {
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (exc) {
    toast('Microphone unavailable: ' + friendlyError(exc, 'permission or device missing'), 'error');
    return null;
  }
  const mime = pickAudioMime();
  try {
    const recorder = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
    return { stream: stream, recorder: recorder, mime: mime };
  } catch (exc) {
    stream.getTracks().forEach(function (track) { track.stop(); });
    toast('Recorder failed: ' + friendlyError(exc, 'please try again'), 'error');
    return null;
  }
}

// One server-sent event block ("event: x" / "data: y" lines) â†’ its name and data text.
function parseSseBlock(block) {
  let name = 'message';
  const data = [];
  block.split('\n').forEach(function (line) {
    if (line.indexOf('event:') === 0) name = line.slice(6).trim();
    else if (line.indexOf('data:') === 0) data.push(line.slice(5).replace(/^ /, ''));
  });
  return { name: name, data: data.join('\n') };
}

// Mirror the session's partial transcripts into the row while it records. A
// fetch stream rather than EventSource: EventSource cannot send the
// Authorization header, and the credential must never ride in the URL.
function subscribePartials(sessionId, transcriptEl) {
  const controller = new AbortController();
  (async function pump() {
    try {
      const res = await api(
        '/api/ha/transcribe/sessions/' + encodeURIComponent(sessionId) + '/events',
        { headers: { Accept: 'text/event-stream' }, signal: controller.signal, timeoutMs: 0 }
      );
      if (!res.ok || !res.body) return;
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      for (;;) {
        const chunk = await reader.read();
        if (chunk.done) return;
        buffer += decoder.decode(chunk.value, { stream: true }).replace(/\r\n/g, '\n');
        let end = buffer.indexOf('\n\n');
        while (end !== -1) {
          const event = parseSseBlock(buffer.slice(0, end));
          buffer = buffer.slice(end + 2);
          if (event.name === 'partial') {
            try {
              const data = JSON.parse(event.data);
              if (typeof data.transcript === 'string') transcriptEl.textContent = data.transcript;
            } catch (_) { /* malformed upstream event is ignored */ }
          }
          end = buffer.indexOf('\n\n');
        }
      }
    } catch (_) { /* partials are best-effort: an aborted or dropped stream just stops them */ }
  })();
  return { close: function () { controller.abort(); } };
}

// Transcribe the finished take and announce it; failures surface in the row and a toast.
async function finishTake(satellite, transcriptEl, chunks, buffered, mimeType, overload) {
  try {
    const result = await transcribeFinal(chunks, buffered, mimeType);
    if (result && result.silent) {
      await announceFinal(satellite, '', transcriptEl);
    } else if (!overload) {
      await announceFinal(satellite, result && result.transcript, transcriptEl);
    }
  } catch (exc) {
    transcriptEl.textContent = friendlyError(exc, 'Transcription failed');
    toast(friendlyError(exc, 'Transcription failed'), 'error');
  }
}

/* Push-to-talk state machine for one satellite row.
 *
 * Second click on the recording button stops it; a click elsewhere while one is
 * live is refused (only one mic may record at a time). The transport is chosen
 * once, up front: a live session gives streaming chunk uploads plus SSE
 * partials, and failing to create one falls back to buffering the whole clip
 * and posting it at the end. The per-step work lives in the helpers above.
 */
async function toggleDictation(satellite, row, button) {
  if (activeDictation && activeDictation.button === button) {
    activeDictation.stop();
    return;
  }
  if (activeDictation) {
    toast('Another room microphone is already recording', 'error');
    return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
    toast('Microphone recording is not supported in this browser', 'error');
    return;
  }

  const transcriptEl = row.querySelector('.ha-live-transcript');
  // Built inside the tap: iOS resumes an AudioContext only within a user gesture.
  const levelSource = createLevelSource();
  const opened = await openRecorder();
  if (!opened) {
    if (levelSource) levelSource.close();
    return;
  }
  const { stream, recorder, mime } = opened;

  let sessionId = null;
  try {
    const created = await jsonApi('/api/ha/transcribe/sessions', { method: 'POST' });
    sessionId = created && created.session_id;
  } catch (_) { /* no session — fall back to the buffered one-shot upload */ }

  // `chunks` non-null is the streaming transport; null is the buffered fallback.
  const chunks = sessionId ? createChunkQueue(sessionId) : null;
  const buffered = [];
  let eventSource = null;
  let overload = false;
  let stopWave = function () {};

  if (chunks) eventSource = subscribePartials(sessionId, transcriptEl);

  recorder.addEventListener('dataavailable', function (event) {
    if (!event.data || !event.data.size) return;
    if (!chunks) {
      buffered.push(event.data);
      return;
    }
    if (chunks.size() >= MAX_QUEUED_CHUNKS) {
      overload = true;
      transcriptEl.textContent = 'Transcription could not keep up — stopping safely…';
      try { recorder.stop(); } catch (_) { /* stop handler still owns cleanup */ }
      return;
    }
    chunks.push(event.data);
    chunks.drain().catch(function (exc) {
      overload = true;
      transcriptEl.textContent = friendlyError(exc, 'Audio stream failed');
      try { recorder.stop(); } catch (_) { /* cleanup below */ }
    });
  });

  recorder.addEventListener('stop', async function () {
    stopWave();
    stream.getTracks().forEach(function (track) { track.stop(); });
    showMicTranscribing(button);
    try {
      await finishTake(satellite, transcriptEl, chunks, buffered, recorder.mimeType || mime, overload);
    } finally {
      teardownDictation(button, satellite, eventSource, chunks, buffered);
      if (levelSource) levelSource.close();
    }
  });

  recorder.start(chunks ? CHUNK_MS : undefined);
  showMicRecording(button, satellite);
  stopWave = attachRecWave(button.querySelector('.ha-mic-glyph'), stream, { source: levelSource });
  transcriptEl.textContent = 'Listening…';
  activeDictation = {
    button: button,
    stop: function () {
      if (recorder.state !== 'inactive') recorder.stop();
    },
  };
}
