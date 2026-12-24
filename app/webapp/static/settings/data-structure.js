/* Settings › Data structure: the vendored viewer, wired to this app.
 *
 * It asks only when Settings opens, never on a poll. `jsonApi` carries the
 * bearer token and opens sign-in on 401.
 */

'use strict';

import { jsonApi } from '../shared/api.js';
import { initDataStructure } from '../_vendored/data/data-structure/data-structure.js';

let structure = null;

// Over plain HTTP there is no clipboard API, so Copy Mermaid falls back to a
// selected textarea. It has to sit inside the open sheet: the page behind a
// modal dialog is inert, so a textarea out there copies nothing.
function copyWithSelection(text) {
  const host = document.querySelector('.data-structure-sheet') || document.body;
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.setAttribute('aria-hidden', 'true');
  area.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;';
  const previous = document.activeElement;
  host.appendChild(area);
  try {
    area.focus();
    area.select();
    area.setSelectionRange(0, text.length);
    return document.execCommand('copy');
  } finally {
    area.remove();
    if (previous && previous.focus) previous.focus();
  }
}

async function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch (exc) {
      console.warn('clipboard API refused, copying from a selection', exc);
    }
  }
  if (!copyWithSelection(text)) throw new Error('the browser blocked the clipboard');
}

export function wireDataStructure() {
  const group = document.getElementById('dataStructure');
  if (!group) return;
  structure = initDataStructure(group, { fetchJson: jsonApi, copyText });
}

export function onDataStructureTab(tab) {
  if (tab === 'settings' && structure) structure.refresh();
}
