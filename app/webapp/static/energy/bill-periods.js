/* History › Money: the billing-period rows.
 *
 * Three rows over the tariff periods: the running bill (so far, projected, and
 * how much of its discount cap the period uses), the last billed period beside
 * its invoice total, and which invoice the prices come from — flagged Stale
 * once that invoice is older than the server's 45-day limit. Every figure is
 * an estimate from /api/energy/bill; hours with no monitoring are named, never
 * priced as zero. */

'use strict';

import { els } from '../state.js';
import { jsonApi } from '../api.js';
import { rowEl } from '../row.js';
import { chipEl } from '../chip.js';

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

function sym(cur) {
  return cur === 'EUR' ? '€' : (cur ? cur + ' ' : '€');
}

// "2026-03-04" → "4 Mar", read as a calendar day (no time-zone shift).
function shortDate(iso) {
  const parts = String(iso || '').split('-');
  return parts.length === 3 ? Number(parts[2]) + ' ' + MONTHS[Number(parts[1]) - 1] : String(iso || '');
}

// An invoice's period_end is the day after its last billed day.
function span(start, end) {
  const last = new Date(end + 'T00:00:00');
  last.setDate(last.getDate() - 1);
  const lastIso = last.getFullYear() + '-' + String(last.getMonth() + 1).padStart(2, '0')
    + '-' + String(last.getDate()).padStart(2, '0');
  return shortDate(start) + '–' + shortDate(lastIso);
}

function money(cur, v) {
  return sym(cur) + Number(v || 0).toFixed(2);
}

function valueEl(text) {
  const value = document.createElement('span');
  value.className = 'row-value';
  value.textContent = text;
  return value;
}

function missingNote(bill) {
  return bill && bill.missing_hours > 0 ? bill.missing_hours + ' h unmonitored' : '';
}

export function renderBillPeriods(body) {
  const list = els.billPeriods;
  if (!list) return;
  const source = body && body.prices_from;
  if (!source) {
    list.hidden = true;
    list.replaceChildren();
    return;
  }
  const cur = body.currency;
  const rows = [];
  const current = body.current;
  if (current) {
    const meta = ['Since ' + shortDate(current.period_start), 'so far ' + money(cur, current.so_far),
      current.discount_cap_used_pct != null ? 'cap ' + Math.round(current.discount_cap_used_pct) + '% used' : '',
      missingNote(current)].filter(Boolean).join(' · ');
    rows.push(rowEl({ title: 'This bill (projected)', meta: meta,
      trail: valueEl(money(cur, current.projected)), className: 'bill-period-row bill-current' }));
  }
  const last = (body.billed || [])[0];
  if (last) {
    const diff = last.diff_pct != null ? (last.diff_pct > 0 ? '+' : '') + last.diff_pct.toFixed(1) + '%' : '';
    const meta = [span(last.period_start, last.period_end), 'invoice ' + money(cur, last.billed_total),
      diff ? 'estimate ' + diff : '', missingNote(last)].filter(Boolean).join(' · ');
    rows.push(rowEl({ title: 'Last bill (estimate)', meta: meta,
      trail: valueEl(money(cur, last.estimate_filled)), className: 'bill-period-row bill-last' }));
  }
  rows.push(rowEl({
    title: 'Prices',
    meta: 'From the invoice of ' + span(source.period_start, source.period_end)
      + ' · ' + source.age_days + ' days old',
    chip: source.stale ? chipEl('Stale', 'attention', 'bill-prices-stale') : null,
    className: 'bill-period-row bill-prices',
  }));
  list.replaceChildren.apply(list, rows);
  list.hidden = false;
}

export async function loadBillPeriods() {
  try {
    renderBillPeriods(await jsonApi('/api/energy/bill'));
  } catch (_) {
    renderBillPeriods(null);
  }
}
