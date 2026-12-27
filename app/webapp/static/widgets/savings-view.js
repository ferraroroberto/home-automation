/* The shared savings card: what a switch saved against what it replaced.
 *
 * Every savings sheet is this one view: the headline figures, the caption, what
 * is not known yet, both sides' cost by category and the monthly chart, with
 * the opportunity cost of the money paid up front as one more category. It
 * reads its endpoint when the sheet opens, never on a timer, and the server
 * does all the arithmetic (src/savings_model.py).
 *
 * A card passes only its domain: the side and category names, its own headline
 * figures and notes, and what it lists under the chart. The sheet's markup
 * holds the dialog, `<prefix>SavingsBody`, `<prefix>SavingsNote` and
 * `<prefix>SavingsData`; the shared part is put at the top of the latter.
 *
 * An unknown figure shows "Unknown" and the note names what is behind it.
 *
 * Lifecycle (data-state on the body): loading, ready, empty, error.
 */

'use strict';

import { jsonApi, isAuthRequired } from '../shared/api.js';
import { emptyStateEl } from './empty-state.js';
import { sheet } from './sheet.js';
import { createSavingsChart, loadChartJs, restyleSavingsChart, setSavingsData } from '../energy/charts.js';

// Twelve pairs of bars fit a phone-width chart.
const CHART_MONTHS = 12;
const OPPORTUNITY = 'opportunity';

const $ = (id) => document.getElementById(id);

function fmtDate(iso, options) {
  return new Date(iso + 'T00:00:00').toLocaleDateString([], options || { day: 'numeric', month: 'short', year: 'numeric' });
}

export function fmtMoney(value, currency, digits) {
  if (value == null) return 'Unknown';
  return new Intl.NumberFormat('en-GB', {
    style: 'currency', currency: currency, minimumFractionDigits: digits, maximumFractionDigits: digits,
  }).format(value);
}

function breakEvenText(breakEven) {
  if (breakEven.state === 'projected') return fmtDate(breakEven.date, { month: 'short', year: 'numeric' });
  return { reached: 'Reached', not_at_this_rate: 'Not at this rate' }[breakEven.state] || 'Unknown';
}

function el(tag, attrs, text) {
  const node = document.createElement(tag);
  Object.entries(attrs || {}).forEach(function ([name, value]) { node.setAttribute(name, value); });
  if (text != null) node.textContent = text;
  return node;
}

function categoryLabels(config, data) {
  const labels = { ...config.categories };
  if (data.categories[OPPORTUNITY]) labels[OPPORTUNITY] = 'Opportunity cost';
  return labels;
}

function captionText(config, data) {
  const out = [...config.captionLead(data), 'Since ' + fmtDate(data.since)];
  if (data.up_front_eur != null) out.push(fmtMoney(data.up_front_eur, data.currency, 0) + ' ' + config.upFrontLabel);
  if (data.estimated) out.push('partly estimated');
  return out.join(' · ');
}

// What the totals leave out, by what would complete them.
function gapsText(config, data) {
  const labels = categoryLabels(config, data);
  const lines = [];
  if (data.missing.length) lines.push('Not known yet: ' + data.missing.map(config.gapLabel).join(', ') + '.');
  const left = Object.keys(labels).filter(function (c) { return !data.counted.includes(c); });
  if (left.length && data.saved_eur != null) {
    lines.push('Left out of the totals for ' + config.bothSides + ': ' +
      left.map(function (c) { return labels[c].toLowerCase(); }).join(', ') + '.');
  }
  return lines.concat(config.extraGaps(data)).join(' ');
}

function tableRows(config, data) {
  function row(label, figures, total) {
    const tr = el('tr', total ? { class: 'savings-total' } : null);
    tr.appendChild(el('th', { scope: 'row' }, label));
    figures.forEach(function (figure) {
      tr.appendChild(el('td', figure == null ? { class: 'muted' } : null, fmtMoney(figure, data.currency, 0)));
    });
    return tr;
  }
  const rows = Object.entries(categoryLabels(config, data)).map(function ([name, label]) {
    const c = data.categories[name];
    return row(label, [c.after, c.before, c.saved]);
  });
  rows.push(row('Total', [data.after_eur, data.before_eur, data.saved_eur], true));
  return rows;
}

function statsList(config) {
  const stats = el('dl', { class: 'tesla-history-stats', 'data-testid': config.prefix + '-savings-stats' });
  [{ id: 'Saved', label: 'Saved so far' }, { id: 'BreakEven', label: 'Break-even' }, ...config.stats]
    .forEach(function (stat) {
      const box = el('div', { class: 'tesla-stat' });
      box.append(el('dt', null, stat.label), el('dd', { id: config.prefix + 'Stat' + stat.id }, '—'));
      stats.appendChild(box);
    });
  return stats;
}

function costTable(config) {
  const table = el('table', { class: 'savings-table', 'data-testid': config.prefix + '-savings-table' });
  const head = el('tr');
  ['Cost so far', config.sides.after, config.sides.before, 'Saved']
    .forEach(function (label) { head.appendChild(el('th', { scope: 'col' }, label)); });
  const thead = el('thead');
  thead.appendChild(head);
  const tbody = el('tbody', { id: config.prefix + 'SavingsTable' });
  table.append(thead, tbody);
  return { table: table, tbody: tbody };
}

// The shared part of the sheet, put above what the card lists itself.
function buildShared(config) {
  const note = (name, attrs) => el('p', { id: config.prefix + name, class: 'muted small tesla-history-caption', ...attrs });
  const cost = costTable(config);
  const heading = el('h3', { class: 'sheet-section-head' });
  heading.innerHTML = '<svg class="icon" aria-hidden="true"><use href="#i-chart-line"></use></svg>Cost per month';
  const wrap = el('div', { class: 'chart-wrap tesla-chart-wrap' });
  const canvas = el('canvas', { id: config.prefix + 'SavingsChart', 'aria-label': config.chartLabel, role: 'img' });
  wrap.appendChild(canvas);
  const parts = {
    caption: note('SavingsCaption'),
    gaps: note('SavingsGaps', { 'data-testid': config.prefix + '-savings-gaps' }),
    notes: config.notes.map(function (n) { return note(n.id, { 'data-testid': n.testId }); }),
    tbody: cost.tbody,
    canvas: canvas,
  };
  $(config.prefix + 'SavingsData')
    .prepend(statsList(config), parts.caption, parts.gaps, ...parts.notes, cost.table, heading, wrap);
  return parts;
}

function fillShared(config, parts, data) {
  $(config.prefix + 'StatSaved').textContent = fmtMoney(data.saved_eur, data.currency, 0);
  $(config.prefix + 'StatBreakEven').textContent = breakEvenText(data.break_even);
  config.stats.forEach(function (stat) { $(config.prefix + 'Stat' + stat.id).textContent = stat.text(data); });
  parts.caption.textContent = captionText(config, data);
  const gaps = gapsText(config, data);
  parts.gaps.textContent = gaps;
  parts.gaps.hidden = !gaps;
  config.notes.forEach(function (n, i) { parts.notes[i].textContent = n.text(data); });
  parts.tbody.replaceChildren(...tableRows(config, data));
}

/* config:
 *   prefix        ids are <prefix>…, test ids <prefix>-savings-…
 *   endpoint      the savings view's URL, or () => it
 *   sides         { after, before }: the column and chart names
 *   categories    { key: label }, in table order; the first is the one without which there is no total
 *   bothSides     what "Left out of the totals for …" names
 *   stats         [{ id, label, text(data) }] after Saved so far and Break-even
 *   notes         [{ id, testId, text(data) }] under the gaps
 *   gapLabel      (key) => the name of a missing input
 *   extraGaps     (data) => more sentences for the gaps note
 *   chartLabel    the chart's accessible name
 *   restLabel     what the chart calls every category but the first (default 'fixed')
 *   upFrontLabel  what follows the money in the caption (default 'extra paid up front')
 *   captionLead   (data) => words that open the caption
 *   loadingText
 *   emptyText     (body) => why there is nothing to show, or null when there is
 *   onOpen        () => reset the card's own list
 *   renderDetails (data) => draw what the card lists under the chart
 */
export function savingsView(options) {
  const config = { upFrontLabel: 'extra paid up front', captionLead: function () { return []; }, ...options };
  const url = typeof config.endpoint === 'function' ? config.endpoint : function () { return config.endpoint; };
  const id = (name) => config.prefix + name;
  const primary = Object.keys(config.categories)[0];
  let chart = null;
  let data = null;
  let loadSeq = 0;
  let parts = null;

  function showNote(node) {
    $(id('SavingsNote')).replaceChildren(node);
    $(id('SavingsNote')).hidden = false;
    $(id('SavingsData')).hidden = true;
  }

  function setState(state) {
    $(id('SavingsBody')).dataset.state = state;
  }

  async function render() {
    if (!parts) parts = buildShared(config);
    fillShared(config, parts, data);
    config.renderDetails(data);
    $(id('SavingsNote')).hidden = true;
    $(id('SavingsData')).hidden = false;
    setState('ready');
    // The chart is built once the sheet is open: Chart.js sizes to a visible box.
    await loadChartJs();
    if (!chart) chart = createSavingsChart(parts.canvas, config.sides, config.categories[primary], config.restLabel);
    setSavingsData(chart, data.months.slice(-CHART_MONTHS), data.counted, primary);
  }

  async function load() {
    const seq = ++loadSeq;
    if (!data) {
      setState('loading');
      showNote(emptyStateEl('euro', config.loadingText));
    }
    let body;
    try {
      body = await jsonApi(url());
    } catch (exc) {
      if (seq !== loadSeq || isAuthRequired(exc)) return;
      data = null;
      setState('error');
      showNote(emptyStateEl('triangle-alert', 'Savings are unavailable right now', {
        actionLabel: 'Retry', onAction: load,
      }));
      return;
    }
    if (seq !== loadSeq) return;
    const empty = config.emptyText(body);
    if (empty) {
      data = null;
      setState('empty');
      showNote(emptyStateEl('euro', empty));
      return;
    }
    data = body;
    await render();
  }

  return {
    reload: load,
    restyle: function () { restyleSavingsChart(chart); },
    wire: function () {
      const opener = $(id('SavingsOpen'));
      if (!opener) return;
      const dialog = sheet($(id('SavingsSheet')), {
        model: 'instant',
        closeButton: $(id('SavingsClose')),
        doneButton: $(id('SavingsDone')),
      });
      opener.addEventListener('click', function () {
        config.onOpen();
        dialog.open(opener);
        load();
      });
    },
  };
}
