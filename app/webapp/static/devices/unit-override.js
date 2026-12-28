/* The manual-override line: "Overridden · until 22:00 · Resume".
 *
 * A unit set by hand differently from its schedule (power, mode, setpoint, fan
 * or vanes; in the app, on the unit's remote or in the vendor app) holds until the unit's next schedule entry; the server says
 * when that is (`unit.override.until`, null with no entry ahead). The unit's
 * row and its sheet draw this same line.
 */

'use strict';

const DAY_MS = 24 * 60 * 60 * 1000;

// "until 22:00"; the weekday leads when the entry is a day or more away, where
// a bare time would read as today's.
export function overrideUntil(override) {
  const at = override.until ? Date.parse(override.until) : NaN;
  if (!Number.isFinite(at)) return 'until next schedule';
  const time = override.until.slice(11, 16);
  if (at - Date.now() < DAY_MS) return 'until ' + time;
  const day = new Date(override.until.slice(0, 10) + 'T12:00:00');
  return 'until ' + day.toLocaleDateString(undefined, { weekday: 'short' }) + ' ' + time;
}

// The line for an overridden unit, null for any other. `onResume(btn)` gets
// the tap; `label` names the unit for assistive tech.
export function overrideLine(unit, label, opts) {
  if (!unit.override) return null;
  const line = document.createElement('div');
  line.className = 'unit-override';
  const words = document.createElement('span');
  words.className = 'unit-override-text';
  words.textContent = 'Overridden · ' + overrideUntil(unit.override) + ' ·';
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'unit-override-resume';
  btn.dataset.track = 'ac.resume';
  btn.textContent = 'Resume';
  btn.setAttribute('aria-label', 'Resume the schedule for ' + label);
  btn.disabled = opts.disabled;
  btn.addEventListener('click', function () { opts.onResume(btn); });
  line.append(words, btn);
  return line;
}
