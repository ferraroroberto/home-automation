/* Settings › Google: the vendored connection group, wired to this app.
 *
 * It asks only when Settings opens, never on a poll: each answer is a live
 * call to Google. `jsonApi` carries the bearer token and opens sign-in on 401.
 */

'use strict';

import { jsonApi } from '../shared/api.js';
import { initGoogleConnection } from '../_vendored/access/google-connection/google-connection.js';

let connection = null;

export function wireGoogle() {
  const group = document.getElementById('googleConnection');
  if (!group) return;
  // `google` is the placeholder row's id while the first answer is awaited.
  connection = initGoogleConnection(group, {
    fetchJson: jsonApi,
    glyphs: { calendar: 'calendar', google: 'calendar' },
  });
}

export function onGoogleTab(tab) {
  if (tab === 'settings' && connection) connection.refresh();
}
