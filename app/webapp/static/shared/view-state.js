/* Shared tab view-state machine.
 *
 * `createViewState(snapshotKey)` is the one place every tab-controller module
 * (units/energy/plugs/lights/network/security/cameras/presence/ups/vm) gets
 * its view-state trio: the `<name>ViewState` / `<name>UpdatedAt` /
 * `<name>LiveUnavailable` vars, the `set<Name>ViewState(next, opts)` mutator,
 * and `lastUpdatedLabel()`. It hides those vars in a closure (same shape as
 * poll.js's `createPoller`) and returns
 * `{state, set, liveUnavailable, lastUpdatedLabel}`. `snapshotKey` names the
 * `state.snapshotUpdatedAt` entry used as the label's fallback timestamp —
 * omit it for tabs without a persisted snapshot.
 */

'use strict';

import { reportFetchFailure, reportFetchOk, state } from './state.js';
import { emptyStateEl } from '../widgets/empty-state.js';
import { saveSnapshot, restoreSnapshot, snapshotLabel } from './snapshots.js';
import { isAuthRequired, jsonApi } from './api.js';
import { createPoller } from './poll.js';

/* The declared view states: the one closed set every tab's `data-state`, spinner,
 * empty/error block and stale note read. `IDLE` is the initial state only —
 * nothing returns to it — and `HIDDEN` is a card that is configured off. The
 * string values are the `data-state` attribute values the stylesheets select
 * on, so they are the wire contract with the CSS. */
export const ViewState = Object.freeze({
  IDLE: 'idle',
  LOADING: 'loading',
  READY: 'ready',
  EMPTY: 'empty',
  ERROR: 'error',
  STALE: 'stale',
  HIDDEN: 'hidden',
});

const VIEW_STATES = new Set(Object.values(ViewState));

/* What happened to a tab's data, as `deriveViewState` takes it. */
export const ViewOutcome = Object.freeze({
  FETCHED: 'fetched',
  RESTORED: 'restored',
  FAILED: 'failed',
});

/* A legal move is to any declared state except IDLE (the starting state, never
 * a destination). An unknown name is refused, never stored. */
export function canTransition(from, to) {
  return VIEW_STATES.has(to) && to !== ViewState.IDLE && VIEW_STATES.has(from);
}

/* The one place an outcome becomes a view state. `ready` is the tab's own "did
 * the body hold anything" answer, `hasData` its "is there last-good data still
 * on screen" answer: a live body is READY or EMPTY, a saved snapshot is STALE
 * or EMPTY, and a failed fetch keeps STALE data on screen or falls to ERROR. */
export function deriveViewState(outcome, facts) {
  const { ready = false, hasData = false } = facts || {};
  if (outcome === ViewOutcome.FETCHED) return ready ? ViewState.READY : ViewState.EMPTY;
  if (outcome === ViewOutcome.RESTORED) return ready ? ViewState.STALE : ViewState.EMPTY;
  if (outcome === ViewOutcome.FAILED) return hasData ? ViewState.STALE : ViewState.ERROR;
  throw new Error('deriveViewState: unknown outcome ' + outcome);
}

/* True while a tab has not yet answered (nothing fetched, or a fetch in flight). */
export function isReading(viewState) {
  return viewState === ViewState.IDLE || viewState === ViewState.LOADING;
}

export function createViewState(snapshotKey) {
  let current = ViewState.IDLE;
  let updatedAt = null;
  let liveUnavailable = false;
  return {
    get state() { return current; },
    get liveUnavailable() { return liveUnavailable; },
    set(next, opts) {
      if (!canTransition(current, next)) {
        console.warn('view-state: refused ' + current + ' -> ' + next);
        return;
      }
      current = next;
      if (opts && opts.updatedAt) updatedAt = opts.updatedAt;
      if (opts && Object.prototype.hasOwnProperty.call(opts, 'liveUnavailable')) {
        liveUnavailable = opts.liveUnavailable;
      }
    },
    lastUpdatedLabel() {
      const raw = updatedAt || (snapshotKey ? state.snapshotUpdatedAt[snapshotKey] : null);
      const updated = raw instanceof Date ? raw : new Date(raw || '');
      if (Number.isNaN(updated.getTime())) return 'Last updated earlier';
      return 'Last updated ' + updated.toLocaleTimeString([], {
        hour: '2-digit',
        minute: '2-digit',
      });
    },
  };
}

// The thin "showing older data" line every tab paints while stale (one
// helper rather than per-module copies, each with its own near-identical CSS class).
// The shared look is `.stale-note`; `extraClass` carries only the per-tab
// margin modifiers that genuinely differ (security, ups).
export function staleNoteEl(text, extraClass) {
  const note = document.createElement('p');
  note.className = 'muted small stale-note' + (extraClass ? ' ' + extraClass : '');
  note.textContent = text;
  return note;
}

/** The stale line's text: a snapshot-backed tab says "Last saved …" until a
 *  live fetch has actually failed; a tab with no snapshot always says the
 *  live source is unavailable. */
export function staleText(view, snapshotKey) {
  if (snapshotKey && !view.liveUnavailable) return snapshotLabel(snapshotKey);
  return view.lastUpdatedLabel() + ' · live data unavailable';
}

/* Render one tab's loading / empty / error / stale feedback into its dedicated
 * feedback host. Every tab with such a host — AC, energy, plugs,
 * network, security — used to hand-roll the identical branch ladder: stamp
 * `data-state`, clear the host, unhide it, then append either an `emptyStateEl`
 * (loading/empty/error) or the stale note, falling through to `hidden = true`
 * when the view is ready.
 *
 * `opts`:
 *   paneEl       element carrying `data-state` (defaults to the host itself —
 *                the Plugs card has no separate pane)
 *   ariaBusy     also stamp `aria-busy` on that element (AC + energy do)
 *   icon         glyph for the empty/error blocks
 *   loadingIcon  glyph for the loading block (defaults to `icon`)
 *   loadingLabel / emptyLabel / errorLabel   copy per branch; omit `emptyLabel`
 *                for a tab that never reports 'empty'
 *   snapshotKey  snapshot whose "Last saved" label the stale line falls back to
 *   staleClass   extra class on the stale note (per-tab margin modifier)
 *   onRetry      handler behind the empty/error blocks' Retry button
 */
export function renderFeedback(view, hostEl, opts) {
  if (!hostEl) return;
  const options = opts || {};
  const stateEl = options.paneEl || hostEl;
  stateEl.dataset.state = view.state;
  if (options.ariaBusy) {
    stateEl.setAttribute('aria-busy', view.state === ViewState.LOADING ? 'true' : 'false');
  }
  hostEl.innerHTML = '';
  hostEl.hidden = false;
  const retry = options.onRetry
    ? { actionLabel: 'Retry', onAction: options.onRetry }
    : null;

  if (view.state === ViewState.LOADING) {
    hostEl.appendChild(emptyStateEl(options.loadingIcon || options.icon, options.loadingLabel));
    return;
  }
  if (view.state === ViewState.EMPTY && options.emptyLabel) {
    hostEl.appendChild(emptyStateEl(options.icon, options.emptyLabel, retry));
    return;
  }
  if (view.state === ViewState.ERROR) {
    hostEl.appendChild(emptyStateEl(options.icon, options.errorLabel, retry));
    return;
  }
  if (view.state === ViewState.STALE) {
    hostEl.appendChild(staleNoteEl(staleText(view, options.snapshotKey), options.staleClass));
    return;
  }
  hostEl.hidden = true;
}

/* Move one tab's view into its post-failure state: degrade to
 * 'stale' when last-good data is still on screen and 'error' when there is
 * nothing to fall back to, toast the failure transition once, then repaint.
 * `hasData` is the tab's own "is there anything left to show" test; `scope` and
 * `label` are `reportFetchFailure`'s; `render` does the tab's repaint plus any
 * extra it needs (disabling stale actions, updating a meta line).
 */
export function markTabFailure(view, opts) {
  view.set(deriveViewState(ViewOutcome.FAILED, { hasData: opts.hasData }), { liveUnavailable: true });
  reportFetchFailure(opts.scope, { message: 'live data unavailable' }, opts.label);
  if (opts.render) opts.render();
}

/* The per-tab fetch workflow: `load()` sets 'loading' when there
 * is nothing on screen yet, GETs `url`, then runs the shared success path
 * (`applySuccess`, also exported standalone for a sibling action — e.g. the
 * plugs pair button — that lands a body from a different endpoint): reports
 * success, saves the snapshot, hands the body to `apply` (assign `state.*`,
 * return whether anything came back), flips the view to 'ready'/'empty' and
 * repaints. On failure, `load()` returns quietly on an auth redirect, else
 * degrades via `markTabFailure`. `restore()` repeats the same apply →
 * view('stale'/'empty') → render from the saved snapshot — the one path every
 * tab controller (`loadLights`/`loadPlugs`+`applyPlugsBody`/`loadUnits`/
 * `loadUps`/`loadCameras` and their matching `restore*Snapshot`s) shares.
 *
 * `beforeFetch` (optional) runs before the GET (cameras' token fetch).
 * `afterLoad` (optional) runs once `load()` settles — on success and on a
 * real failure, but never after a quiet auth-redirect return (units' open-
 * sheet refresh, which must not act on stale/absent data). `persistSnapshot:
 * false` (cameras — live-only, nothing to cache) skips save/restore
 * entirely; `restore()` is then a no-op. `hasAnyData` (optional, defaults to
 * `hasData`) gates only the loading-spinner check — UPS tells "nothing
 * fetched yet" from "fetched but unavailable" apart (the loading gate is the
 * former, `markTabFailure`'s stale/error fallback is the latter), the one
 * module here where those two aren't the same question.
 */
export function createTabLoader(opts) {
  const { url, scope, label, view, hasData, apply, render, beforeFetch, afterLoad } = opts;
  const hasAnyData = opts.hasAnyData || hasData;
  const persistSnapshot = opts.persistSnapshot !== false;

  function applySuccess(body) {
    reportFetchOk(scope);
    if (persistSnapshot) saveSnapshot(scope, body);
    const ready = apply(body);
    view.set(deriveViewState(ViewOutcome.FETCHED, { ready }), { updatedAt: new Date(), liveUnavailable: false });
    render();
  }

  async function load() {
    if (!hasAnyData()) {
      view.set(ViewState.LOADING, { liveUnavailable: false });
      render();
    }
    try {
      if (beforeFetch) await beforeFetch();
      applySuccess(await jsonApi(url));
    } catch (exc) {
      if (isAuthRequired(exc)) return;
      markTabFailure(view, { hasData: hasData(), scope, label, render });
      if (afterLoad) afterLoad();
      return;
    }
    if (afterLoad) afterLoad();
  }

  function restore() {
    if (!persistSnapshot) return;
    const body = restoreSnapshot(scope);
    if (!body) return;
    const ready = apply(body);
    view.set(deriveViewState(ViewOutcome.RESTORED, { ready }), {
      updatedAt: state.snapshotUpdatedAt[scope],
      liveUnavailable: false,
    });
    render();
  }

  return { load, restore, applySuccess };
}

/* The matching "load now, poll while one of `activeTabs` is open, else stop"
 * gate the lights/plugs `on*Tab` handlers hand-rolled identically.
 * `units`/`ups` keep their own — each varies the poll interval or does
 * extra per-tab work the plain gate doesn't model. */
export function createTabPollGate(load, activeTabs, pollMs) {
  const schedule = createPoller(load);
  const active = Array.isArray(activeTabs) ? activeTabs : [activeTabs];
  return function (tab) {
    if (active.indexOf(tab) !== -1) {
      load();
      schedule(pollMs);
    } else {
      schedule(0);
    }
  };
}
