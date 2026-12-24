/* Tab switcher: Home | AC | Energy | Devices | Security (data-tab ids keep
 * their historical 'iot' / 'security' names — only the labels changed).
 * Settings is no tab (six tabs exceed the five a bottom bar
 * holds): every page header's gear opens its full-page dialog over the
 * current tab, and its close or Escape returns to that tab.
 *
 * Thin adapter over the vendored _vendored/shell/nav/nav-tabs.js — that
 * file owns tab/pane discovery, ARIA + roving tabindex, localStorage
 * persistence and the sliding active capsule. This module only keeps
 * state.tab in sync and opens Settings. */

'use strict';

import { state, TAB_KEY } from './shared/state.js';
import { initNavTabs } from './_vendored/shell/nav/nav-tabs.js';

// Tabs folded into 'iot'. The vendored switcher drops a stored tab
// name it doesn't recognise and falls back to the first one, so without this an
// installed PWA parked on Plugs or Light silently reopens on Home. Rewriting the
// key up front (rather than mapping at read time) means the migration runs once
// and then costs nothing. The Net tab joins them: its content is the Devices tab's
// Network group.
const RETIRED_TABS = ['plugs', 'lights', 'network'];

// The vendored nav owns the count badge; set once
// wireTabs has run.
let nav = null;
// wireTabs' tab-change handler, kept so showSettings can run it too.
let tabHandler = null;

// A tab's count badge, painted by the vendored
// nav's setBadge: `tone` 'danger' repaints that one badge in the danger fill,
// anything else is attention. Pass 0 to clear it.
export function setTabBadge(tab, count, noun, tone) {
  if (!nav) return;
  nav.setBadge(tab, count, noun, tone);
}

function migrateStoredTab() {
  try {
    const stored = localStorage.getItem(TAB_KEY);
    if (RETIRED_TABS.includes(stored)) localStorage.setItem(TAB_KEY, 'iot');
  } catch (_) { /* private mode */ }
}

// The Settings page is a modal <dialog>, and its top layer covers everything
// outside it: the page's one toast rides inside while the page is open.
function moveToast(into) {
  const toast = document.getElementById('toast');
  if (toast && toast.parentElement !== into) into.appendChild(toast);
}

// Show the Settings page over the current tab. The tab underneath keeps its
// pane and its nav selection; state.tab says 'settings' so its polls pause.
// Never written to TAB_KEY, so a reload from Settings reopens the last tab.
function openSettings(onTab) {
  const settings = document.getElementById('paneSettings');
  if (!settings) return;
  if (!settings.open) {
    settings.showModal();
    settings.scrollTop = 0;
    moveToast(settings);
  }
  state.tab = 'settings';
  if (onTab) onTab('settings');
}

// The close button or Escape: back to the tab underneath. A tab switch that
// closed the page has already announced its own tab.
function onSettingsClosed(settings, onTab) {
  moveToast(document.body);
  if (settings.open || state.tab !== 'settings' || !nav) return;
  state.tab = nav.getTab();
  if (onTab) onTab(state.tab);
}

// Open Settings from a link on a tab (the Energy tab's Export rate row);
// the caller then opens the row's sheet (settings.js).
export function showSettings() {
  openSettings(tabHandler);
}

// Open a tab from a link on another one (Home's House card): the nav
// switches as if its tab were tapped, then `target`, the part of that tab the
// link is about, scrolls into view.
export function showTab(tab, target) {
  if (!nav) return;
  nav.setTab(tab);
  if (target) requestAnimationFrame(function () { target.scrollIntoView({ block: 'start' }); });
}

export function wireTabs(onTab) {
  tabHandler = onTab;
  migrateStoredTab();
  nav = initNavTabs({
    storageKey: TAB_KEY,
    onChange: function (tab) {
      state.tab = tab;
      const settings = document.getElementById('paneSettings');
      if (settings && settings.open) settings.close();
      if (onTab) onTab(tab);
    },
  });
  document.querySelectorAll('.settings-open-btn').forEach(function (btn) {
    btn.addEventListener('click', function () { openSettings(onTab); });
  });
  const page = document.getElementById('paneSettings');
  if (!page) return;
  page.addEventListener('close', function () { onSettingsClosed(page, onTab); });
  page.querySelector('.settings-page-close').addEventListener('click', function () { page.close(); });
}
