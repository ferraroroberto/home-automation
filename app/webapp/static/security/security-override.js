/* Alarm-override editor.
 *
 * Per-detector "bypass this zone after N repeated alarms this armed session"
 * rules. RISCO's panel already does an uncontrolled version of this;
 * this lets the user set a tighter, per-zone retry count (1-3) so a
 * windy garden or a roaming animal stops spamming the scene-capture pipeline
 * well before the panel's own limit. Mirrors the pairings editor's
 * load/normalise/render/save shape (security-scene.js), persisting through
 * GET/PUT /api/security/overrides.
 *
 * Detector options come from the already-loaded security state
 * (state.security.zones), same as the scene-pairings editor.
 */

'use strict';

import { state, els, toast } from '../shared/state.js';
import { jsonApi, isAuthRequired } from '../shared/api.js';
import { detectorName, detectorOptions, setSelectOptions } from './security-shared.js';
import { buildToggle, isToggleOn, setToggleState, wireToggle } from '../widgets/toggle.js';
import { denseListEditor } from '../widgets/dense-editor.js';
import { rowEl } from '../widgets/row.js';
import { friendlyError } from '../shared/format.js';

const RETRY_OPTIONS = [1, 2, 3];

function overrideDefaults() {
  return {
    id: 'override-' + Date.now().toString(36),
    enabled: true,
    zone_id: null,
    max_retries: 1,
  };
}

function normalizedOverrides(entries) {
  return (entries || state.securityOverrides || []).map(function (entry, idx) {
    const zoneId = Number(entry.zone_id);
    const retries = Number(entry.max_retries);
    return {
      id: entry.id || ('override-' + (idx + 1)),
      enabled: entry.enabled !== false,
      zone_id: Number.isFinite(zoneId) ? zoneId : null,
      max_retries: RETRY_OPTIONS.includes(retries) ? retries : 1,
    };
  });
}

const overrideEditor = denseListEditor({
  requireLoad: true,
  dialog: els.securityOverrideDialog,
  addButton: els.securityOverrideAdd,
  closeButton: els.securityOverrideEditorClose,
  saveButton: els.securityOverrideSave,
  deleteButton: els.securityOverrideDelete,
  titleEl: els.securityOverrideEditorTitle,
  listEl: els.securityOverrides,
  focusEl: els.securityOverrideZone,
  rowIdAttr: 'data-override-id',
  titles: { add: 'Add override', edit: 'Edit override' },
  deleteConfirm: {
    title: 'Delete this alarm override?',
    message: 'This detector override will be removed permanently.',
  },
  toasts: { saved: 'Override saved', failed: "Couldn't save override" },
  defaults: overrideDefaults,
  getEntries: function () { return state.securityOverrides; },
  setEntries: function (entries) { state.securityOverrides = entries; },
  normalize: normalizedOverrides,
  render: renderSecurityOverrides,
  populate: function (staged) {
    setToggleState(els.securityOverrideEnabled, staged.enabled);
    setSelectOptions(
      els.securityOverrideZone,
      [{ value: '', label: 'Select…' }].concat(detectorOptions().map(function (entry) {
        return { value: entry.id, label: entry.name };
      })),
      staged.zone_id
    );
    setSelectOptions(
      els.securityOverrideRetries,
      RETRY_OPTIONS.map(function (count) {
        return { value: count, label: count + (count === 1 ? ' trigger' : ' triggers') };
      }),
      staged.max_retries
    );
  },
  collect: function (staged) {
    if (staged.zone_id == null) {
      toast('Choose a detector', 'warning');
      els.securityOverrideZone.focus();
      return false;
    }
    staged.enabled = isToggleOn(els.securityOverrideEnabled);
  },
  endpoint: '/api/security/overrides',
  bodyKey: 'entries',
  payloadEntries: function (entries) {
    return entries.filter(function (entry) { return entry.zone_id != null; });
  },
});

export function renderSecurityOverrides() {
  if (!els.securityOverrides || !els.securityOverridesNote) return;
  els.securityOverrides.innerHTML = '';
  state.securityOverrides = normalizedOverrides();

  if (els.securityOverridesCount) {
    const enabled = state.securityOverrides.filter(function (o) { return o.enabled !== false; }).length;
    els.securityOverridesCount.textContent = enabled > 0 ? enabled + ' active' : 'None';
  }

  if (!state.securityOverrides.length) {
    els.securityOverridesNote.hidden = false;
    els.securityOverridesNote.textContent =
      'No overrides configured. Add one so a repeatedly-tripped detector gets bypassed instead of spamming alerts.';
    return;
  }
  els.securityOverridesNote.hidden = true;

  state.securityOverrides.forEach(function (entry, idx) {
    const toggle = buildToggle('security-override-enabled', entry.enabled, function (on) {
      const proposed = state.securityOverrides.map(function (override, overrideIndex) {
        return overrideIndex === idx ? { ...override, enabled: on } : override;
      });
      overrideEditor.save(proposed);
    }, 'security.override-row-enabled');
    toggle.setAttribute('aria-label', 'Enable override for ' + detectorName(entry.zone_id));
    const row = rowEl({
      title: detectorName(entry.zone_id),
      meta: 'Bypass after ' + entry.max_retries +
        (entry.max_retries === 1 ? ' trigger' : ' triggers'),
      openLabel: 'Edit override for ' + detectorName(entry.zone_id),
      onOpen: function (main) { overrideEditor.open(idx, main); },
      trail: toggle,
    });
    row.dataset.overrideId = entry.id;
    els.securityOverrides.appendChild(row);
  });
}

export async function loadSecurityOverrides() {
  if (!els.securityOverrides) return;
  try {
    const body = await jsonApi('/api/security/overrides');
    state.securityOverrides = (body && body.entries) || [];
    overrideEditor.setLoaded(true);
  } catch (exc) {
    if (isAuthRequired(exc)) return;
    overrideEditor.setLoaded(false);
    state.securityOverrides = state.securityOverrides || [];
    if (els.securityOverridesNote) {
      els.securityOverridesNote.hidden = false;
      els.securityOverridesNote.textContent = friendlyError(exc, 'Failed to load overrides.');
    }
  }
  renderSecurityOverrides();
}

export function wireSecurityOverrides() {
  if (!els.securityOverrideAdd || !els.securityOverrideDialog) return;
  wireToggle(els.securityOverrideEnabled, function (on) {
    if (overrideEditor.staged) overrideEditor.staged.enabled = on;
  });
  els.securityOverrideZone.addEventListener('change', function () {
    const staged = overrideEditor.staged;
    if (!staged) return;
    staged.zone_id = els.securityOverrideZone.value === ''
      ? null : Number(els.securityOverrideZone.value);
  });
  els.securityOverrideRetries.addEventListener('change', function () {
    const staged = overrideEditor.staged;
    if (staged) staged.max_retries = Number(els.securityOverrideRetries.value);
  });
  overrideEditor.wire();
}
