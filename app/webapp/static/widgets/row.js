/* One row renderer.
 *
 * design.md `action-row` + `avatar`: a flat row whose tap opens the item's
 * sheet, with exactly one leading slot, a 600-weight title on one line, at
 * most one muted meta line (which a status chip may close, for an exception
 * only), and exactly one trailing item: a switch, a value, or a segmented
 * verb. Rows of different tabs that show the same kind of thing use this one
 * renderer; a tab that needs a variation adds an optional field here.
 *
 * The anatomy is the vendored action-row (_vendored/controls/action-row/, verbatim):
 * `.action-row-main` is the stretched tap target and the trailing item is its
 * sibling, so a tap on the switch never also opens the sheet. Two parts are
 * this app's until the vendored action-row takes them upstream: the leading
 * avatar inside the tap target, and a trailing item that is not a kebab.
 *
 * Avatar badge = connected (design.md: "alive and nothing else"): 'up' while
 * the device is connected and running, 'down' when it should be reachable and
 * is not, no badge otherwise (plainly off). It is decoration: whatever it
 * says, the meta line or the switch says too.
 *
 * rowEl(opts):
 *   glyph, badge     the avatar's icon name and 'up' | 'down' | null
 *   mark             optional: an accent dot on the avatar's top corner, for a
 *                    unit someone took off its automation; `note` says it
 *   time             optional tabular time leading the row in place of the
 *                    avatar (design.md: a leading slot may be a time value),
 *                    inside the tap target: Recent events, Next up
 *   title            the row's name
 *   meta             optional muted line: text, or a node when it carries a
 *                    glyph (an arrow is a Lucide icon, never a character)
 *   tail             optional figure (a count, status or duration), a string
 *                    or node, in the non-shrinking `.action-row-meta-tail`
 *                    after the words, so an ellipsis never cuts it
 *   chip             optional exception chip element closing the meta line
 *   openLabel        optional aria-label for the tap target (default: its
 *                    own text, title then meta)
 *   onOpen(btn)      tap handler; the row is inert text without one
 *   chevron          optional: a chevron closes the tap target, for a row
 *                    that only opens its sheet (no trailing item)
 *   lead             optional leading element *outside* the tap target, in
 *                    place of the avatar, for a lead with its own action (a
 *                    camera's last-frame thumbnail zooms)
 *   trail            optional trailing element (a switch, a value)
 *   note             optional element on its own line under the row, outside
 *                    the tap target, for a state with its own action
 *   className        extra class on the row
 *   track            optional usage-log control id (`data-track`) on the
 *                    tap target: a developer-chosen constant, never the title
 * Returns the <li>; the caller appends it to a `<ul class="action-rows">`
 * inside a `.card.action-list`.
 */

'use strict';

import { icon } from '../_vendored/shell/icons/icons.js';

export function avatarEl(glyph, badge, mark) {
  const av = document.createElement('span');
  av.className = 'row-avatar';
  av.setAttribute('aria-hidden', 'true');
  av.innerHTML = icon(glyph);
  if (badge === 'up' || badge === 'down') av.dataset.badge = badge;
  if (mark) av.dataset.mark = 'override';
  return av;
}

export function rowEl(opts) {
  const li = document.createElement('li');
  li.className = 'action-row' + (opts.className ? ' ' + opts.className : '');

  const main = document.createElement(opts.onOpen ? 'button' : 'div');
  main.className = 'action-row-main';
  if (opts.onOpen) {
    main.type = 'button';
    if (opts.openLabel) main.setAttribute('aria-label', opts.openLabel);
    // dynamic-id-exempt: every caller passes a literal `track:` id
    if (opts.track) main.dataset.track = opts.track;
    main.addEventListener('click', function () { opts.onOpen(main); });
  }
  if (opts.time) {
    const time = document.createElement('span');
    time.className = 'row-time';
    time.textContent = opts.time;
    main.appendChild(time);
  } else if (opts.glyph) {
    main.classList.add('has-avatar');
    main.appendChild(avatarEl(opts.glyph, opts.badge, opts.mark));
  }

  const text = document.createElement('span');
  text.className = 'action-row-text';
  const title = document.createElement('span');
  title.className = 'action-row-title';
  title.textContent = opts.title;
  text.appendChild(title);
  if (opts.meta || opts.tail || opts.chip) {
    const meta = document.createElement('span');
    meta.className = 'action-row-meta';
    if (opts.meta || opts.tail) {
      // An empty words span still switches the meta to the split layout.
      const words = document.createElement('span');
      words.className = 'action-row-meta-text';
      if (typeof opts.meta === 'string') words.textContent = opts.meta;
      else if (opts.meta) words.appendChild(opts.meta);
      meta.appendChild(words);
    }
    if (opts.tail) {
      const tail = document.createElement('span');
      tail.className = 'action-row-meta-tail';
      if (typeof opts.tail === 'string') tail.textContent = opts.tail;
      else tail.appendChild(opts.tail);
      meta.appendChild(tail);
    }
    // Outside the truncating span, so an ellipsis never cuts the exception.
    if (opts.chip) meta.appendChild(opts.chip);
    text.appendChild(meta);
  }
  main.appendChild(text);
  if (opts.chevron) {
    main.insertAdjacentHTML('beforeend', icon('chevron-right', 'action-row-chevron'));
  }
  if (opts.lead) {
    opts.lead.classList.add('action-row-lead');
    li.appendChild(opts.lead);
  }
  li.appendChild(main);

  if (opts.trail) {
    opts.trail.classList.add('action-row-trail');
    li.appendChild(opts.trail);
  }
  if (opts.note) {
    li.classList.add('has-note');
    opts.note.classList.add('action-row-note');
    li.appendChild(opts.note);
  }
  return li;
}
