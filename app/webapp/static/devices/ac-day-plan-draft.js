/* AC day plan draft — an unsaved edit of one preset, kept in the page only.
 *
 * A draft starts from the preset's export (GET /api/hvac/presets/{id}), the
 * same form POST /api/hvac/presets takes as `settings`, so saving it is the
 * existing "import as a new preset" call and the original stays untouched.
 * The server plans the draft (POST /api/hvac/day-plan/draft) with the same
 * computation as a saved preset; that call writes nothing.
 *
 * Nothing here reaches the live rules, schedules or units: only loading the
 * saved preset does, through the Presets sheet.
 *
 * No DOM: ac-day-plan.js draws the draft and owns the gestures.
 */

'use strict';

import { jsonApi } from '../shared/api.js';

const PRESETS = '/api/hvac/presets';
const DRAFT_PLAN = '/api/hvac/day-plan/draft';
const STEP_MIN = 5;
const STEP_C = 0.5;
// MELCloud units accept 10–31 °C across every mode.
const MIN_C = 10;
const MAX_C = 31;
const LAST_MINUTE = 24 * 60 - STEP_MIN;

let base = null;      // { id, name } of the preset the draft started from
let original = null;  // the export as read, to tell what changed
let settings = null;  // the draft, in the export form
let draftSeq = 0;     // moves when the draft ends: what was asked for it is stale
let planSeq = 0;      // moves with every planning asked, so only the newest counts

function copy(value) {
  return JSON.parse(JSON.stringify(value));
}

export function snapMinute(minute) {
  return Math.max(0, Math.min(LAST_MINUTE, Math.round(minute / STEP_MIN) * STEP_MIN));
}

export function snapDegrees(value) {
  return Math.max(MIN_C, Math.min(MAX_C, Math.round(value / STEP_C) * STEP_C));
}

export function minuteClock(minute) {
  return String(Math.floor(minute / 60)).padStart(2, '0') + ':' + String(minute % 60).padStart(2, '0');
}

export function isDrafting() {
  return settings !== null;
}

export function draftBase() {
  return base;
}

/* Resolves to false when the draft was closed, or started meanwhile, during the read. */
export async function startDraft(preset) {
  const seq = draftSeq;
  const exported = await jsonApi(PRESETS + '/' + encodeURIComponent(preset.id));
  const form = { rules: exported.rules, schedules: exported.schedules, boost_coordinator: exported.boost_coordinator };
  if (seq !== draftSeq) return false;
  draftSeq += 1;
  base = { id: preset.id, name: preset.name };
  original = copy(form);
  settings = copy(form);
  return true;
}

export function endDraft() {
  draftSeq += 1;
  planSeq += 1;
  base = null;
  original = null;
  settings = null;
}

function entryOf(stored, unitId, entryId) {
  return ((stored.schedules || {})[unitId] || []).find(function (e) { return e.id === entryId; }) || null;
}

/* Move one point of the draft: `minute` to the entry's time, `degrees` to the
   field its aim comes from (the entry's set temperature, or the rule's target
   for the mode and day kind). Either may be null to leave it. */
export function movePoint(unitId, point, minute, degrees) {
  const entry = entryOf(settings, unitId, point.entry_id);
  if (!entry) return;
  if (minute != null) entry.time = minuteClock(snapMinute(minute));
  if (degrees == null || !point.aim_field) return;
  const value = snapDegrees(degrees);
  if (point.aim_field === 'set_temperature') {
    entry.set_temperature = value;
  } else {
    const rule = (settings.rules || {})[unitId];
    if (rule) rule[point.aim_field] = value;
  }
}

/* How many times and temperatures differ from the preset the draft came from. */
export function changeCount() {
  if (!settings) return 0;
  let n = 0;
  Object.keys(settings.schedules || {}).forEach(function (unitId) {
    settings.schedules[unitId].forEach(function (entry) {
      const was = entryOf(original, unitId, entry.id) || {};
      if (entry.time !== was.time) n += 1;
      if (entry.set_temperature !== was.set_temperature) n += 1;
    });
  });
  Object.keys(settings.rules || {}).forEach(function (unitId) {
    const rule = settings.rules[unitId];
    const was = (original.rules || {})[unitId] || {};
    Object.keys(rule).forEach(function (key) {
      if (/target$/.test(key) && rule[key] !== was[key]) n += 1;
    });
  });
  return n;
}

/* The draft's plan for `date`, in the shape of one entry of the day plan's `plans`.
   Resolves to null, failed or not, once the draft has ended or a newer planning
   was asked: that answer must not reach the screen. */
export async function planDraft(date) {
  const seq = ++planSeq;
  let reply;
  try {
    reply = await jsonApi(DRAFT_PLAN, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ date: date, settings: settings }),
    });
  } catch (exc) {
    if (seq !== planSeq) return null;
    throw exc;
  }
  if (seq !== planSeq) return null;
  return { id: 'draft', name: 'Draft', units: reply.units, points: reply.points };
}

/* Save the draft as a new preset named `name`; resolves to the new preset's id. */
export async function saveDraft(name) {
  const listing = await jsonApi(PRESETS, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: name, settings: settings }),
  });
  const wanted = name.trim().toLowerCase();
  const made = listing.presets.find(function (p) { return p.name.toLowerCase() === wanted; });
  return made ? made.id : null;
}
