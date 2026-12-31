/* The shared part of every schedule editor and schedule row.
 *
 * `scheduleFields(config)` builds the fields all schedules have (Enabled,
 * Time, Just once with its Date, Days, the next-run line) into `config.root`,
 * an empty element in the feature's dialog; the feature's own action fields
 * sit beside it as plain markup. `scheduleEntry` reads those fields off a
 * stored entry, and the row helpers put them into words, so a feature's
 * module holds only its action.
 *
 * An entry is the server's ScheduleCore (src/_schedule_store.py): `id`,
 * `enabled`, `time`, `days`, `date` (a one-off, `days` then ignored) and the
 * read-only `next_fire`. The server works the next run out; nothing here does.
 *
 * Config: `root`, `prefix` (element ids are `<prefix>Enabled`, `...Time`,
 * `...Once`, `...DateRow`, `...Date`, `...DaysBlock`, `...Days`, `...Next`),
 * `defaultTime`. Returns `{timeEl, populate(staged), collect(staged)}` for
 * denseListEditor's `focusEl`, `populate` and `collect`.
 */

'use strict';

import { toast } from '../shared/state.js';
import { wireDateRow, isDay } from '../shared/row-fields.js';
import { isToggleOn, setToggleState, toggleMarkup, wireToggle } from './toggle.js';
import { localIsoDate } from '../shared/format.js';
import { ALL_DAYS, daysSummary, renderDayPicker } from '../shared/days.js';

// The shared fields of a stored entry, safe to render and to PUT back.
export function scheduleEntry(entry, fallbackId, defaultTime) {
  const days = Array.isArray(entry.days)
    ? ALL_DAYS.filter(function (day) { return entry.days.includes(day); })
    : [];
  return {
    id: entry.id || fallbackId,
    enabled: entry.enabled !== false,
    time: entry.time || defaultTime,
    days: days.length ? days : ALL_DAYS.slice(),
    date: entry.date || null,
    next_fire: entry.next_fire || null,
  };
}

// A local date in words: Today, Tomorrow, else "Sat 11 Oct".
export function dateWords(iso) {
  if (iso === localIsoDate()) return 'Today';
  const tomorrow = new Date();
  tomorrow.setDate(tomorrow.getDate() + 1);
  if (iso === localIsoDate(tomorrow)) return 'Tomorrow';
  const day = new Date(iso + 'T00:00:00');
  if (Number.isNaN(day.getTime())) return iso;
  return day.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' });
}

// The next run's home wall `date` and `time`, with the instant `at` for
// ordering. The wall words are read as written: a phone abroad
// shows the time the house will use. Null for none, or one that has passed
// since the read.
export function nextRun(entry) {
  const at = entry.enabled && entry.next_fire ? Date.parse(entry.next_fire) : NaN;
  if (Number.isNaN(at) || at < Date.now()) return null;
  return { at: at, date: entry.next_fire.slice(0, 10), time: entry.next_fire.slice(11, 16) };
}

// A schedule row's meta line: the feature's own words around when it runs.
export function rowSummary(entry, before, after) {
  const when = entry.date ? 'Once · ' + dateWords(entry.date) : daysSummary(entry.days);
  return before.concat(when, after).filter(Boolean).join(' · ');
}

// A schedule row's closing words. The row's title is its time and a one-off's
// meta already names its day, so only a recurring entry needs the next day.
export function rowTail(entry) {
  if (entry.date) return entry.enabled && entry.date < localIsoDate() ? 'Date passed' : '';
  const next = nextRun(entry);
  return next ? 'Next: ' + dateWords(next.date) : '';
}

// denseListEditor's `notice` for a schedule list: the server switches off a
// one-off saved after its time, so one sent on that comes back off is named
// with the reason. Empty when every entry was kept as sent.
export function lateOneOffNotice(sent, saved) {
  const late = sent.find(function (entry) {
    return entry.date && entry.enabled &&
      saved.some(function (kept) { return kept.id === entry.id && !kept.enabled; });
  });
  if (!late) return '';
  return dateWords(late.date) + ' ' + late.time +
    ' has already passed: saved switched off, so it will not run';
}

const row = (label, control) =>
  '<label class="settings-row row-control"><span class="settings-row-label">' + label + '</span>' + control + '</label>';

const FIELDS_MARKUP =
  '<div class="row-control-group" data-row-surface="edit">' +
  row('Enabled',
    '<button data-track="schedule.enabled" data-part="Enabled" type="button" class="toggle" role="switch" aria-label="Enable schedule">' +
    toggleMarkup(false) + '</button>') +
  '<label class="settings-row row-control"><span class="settings-row-label">Time</span>' +
    '<input data-part="Time" type="time" class="row-control-input"></label>' +
  row('Just once',
    '<button data-track="schedule.once" data-part="Once" type="button" class="toggle" role="switch" aria-label="Run just once">' +
    toggleMarkup(false) + '</button>') +
  '<div data-part="DateRow" class="settings-row row-control row-control-dated" hidden>' +
    '<span class="settings-row-label">Date</span>' +
    '<input data-part="Date" type="text" class="row-control-input" placeholder="YYYY-MM-DD" aria-label="Date">' +
    '<button type="button" class="icon-button" data-track="date.pick" aria-label="Pick a date">' +
    '<svg class="icon" aria-hidden="true"><use href="#i-calendar-days"></use></svg></button>' +
    '<input class="row-control-date" type="date" tabindex="-1" aria-hidden="true"></div>' +
  '</div>' +
  '<div data-part="DaysBlock" class="schedule-editor-days-block">' +
    '<span class="schedule-editor-days-label">Days</span>' +
    '<div data-part="Days" class="chip-group alarm-schedule-days"></div></div>' +
  '<p data-part="Next" class="muted small detail-hint schedule-editor-next" hidden></p>';

export function scheduleFields(config) {
  const part = {};
  config.root.innerHTML = FIELDS_MARKUP;
  config.root.querySelectorAll('[data-part]').forEach(function (el) {
    part[el.dataset.part] = el;
    el.id = config.prefix + el.dataset.part;
  });

  wireDateRow(part.DateRow);

  function renderDays(entry) {
    renderDayPicker(part.Days, entry.days, function (days) {
      entry.days = days;
      renderDays(entry);
      hideNext();
    });
  }

  function renderWhen() {
    const once = isToggleOn(part.Once);
    part.DateRow.hidden = !once;
    part.DaysBlock.hidden = once;
  }

  // The line is the saved entry's next run, so an edit makes it out of date
  // until Save gets the server's new one.
  function hideNext() {
    part.Next.hidden = true;
  }

  wireToggle(part.Enabled, hideNext);
  wireToggle(part.Once, function (once) {
    if (once && !part.Date.value) part.Date.value = localIsoDate();
    renderWhen();
    hideNext();
  });
  part.Time.addEventListener('input', hideNext);
  part.Date.addEventListener('input', hideNext);

  return {
    timeEl: part.Time,
    populate: function (entry) {
      setToggleState(part.Enabled, entry.enabled);
      part.Time.value = entry.time;
      setToggleState(part.Once, !!entry.date);
      part.Date.value = entry.date || '';
      renderDays(entry);
      renderWhen();
      const next = nextRun(entry);
      part.Next.textContent = next ? 'Next run: ' + dateWords(next.date) + ' ' + next.time : '';
      part.Next.hidden = !next;
    },
    collect: function (entry) {
      if (isToggleOn(part.Once) && part.Date.value && !isDay(part.Date.value)) {
        toast('Enter the date as YYYY-MM-DD', 'error');
        return false;
      }
      entry.enabled = isToggleOn(part.Enabled);
      entry.time = part.Time.value || config.defaultTime;
      entry.date = isToggleOn(part.Once) ? (part.Date.value || localIsoDate()) : null;
      entry.next_fire = null;
    },
  };
}
