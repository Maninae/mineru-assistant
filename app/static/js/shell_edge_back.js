/*
 * Phone touch conveniences for the non-chat panes (Inbox, Library, Pulse).
 *
 *   - Right swipe from the left edge = the on-screen back button, in the
 *     installed home-screen app only (in a Safari tab that edge swipe is the
 *     browser's own Back, so it is left alone). It clicks whichever back button
 *     is showing (#reader-back at stack level 2, #list-back at level 1), so the
 *     history model in app.js stays the single source of truth. Like the chat's
 *     edge swipe (chat_outer_pane.js), the edge touch is claimed so standalone
 *     iOS cannot run its own history Back from the same swipe as well.
 *     Swipes that start on a button (list rows are buttons), link, field, code
 *     or table are not tracked, so their taps and scrolls stay untouched; in
 *     practice the swipe works from the reader's text and the list's margins.
 *     The claiming (non-passive) listener sits only on the list and reader
 *     columns, and only in the home-screen app, so it never delays scrolling
 *     anywhere else.
 *   - One empty passive touchstart listener on the document switches on :active
 *     in iOS Safari (it never applies :active without some touch listener), so
 *     the CSS pressed states, the only tap feedback a web app gets (no haptics),
 *     show.
 *
 * The chat view is skipped entirely (chat_outer_pane.js owns its edge).
 * Desktop (>= 900px) never reacts.
 */
(function () {
  'use strict';

  const EDGE_ZONE_PX = 24;
  const SWIPE_MIN_DISTANCE_PX = 60;
  const SWIPE_MAX_SLOPE = 0.6;      // |dy| / |dx| above this reads as a vertical scroll
  // Touches that keep their normal meaning even at the screen edge.
  const OWN_GESTURE_SELECTOR = 'button, a, summary, input, textarea, select, pre, table, .chat-view';

  function isMobileLayout() {
    return window.matchMedia('(max-width: 899px)').matches;
  }

  function isStandaloneApp() {
    return window.navigator.standalone === true || window.matchMedia('(display-mode: standalone)').matches;
  }

  // The back button that is on screen right now, or null.
  function visibleBackButton() {
    const shell = document.getElementById('app-shell');
    if (!shell || shell.classList.contains('chat-active')) return null;
    const id = shell.classList.contains('stack-level-2') ? 'reader-back'
      : shell.classList.contains('stack-level-1') ? 'list-back' : '';
    const button = id ? document.getElementById(id) : null;
    return button && !button.hidden ? button : null;
  }

  function attach() {
    let start = null;
    document.addEventListener('touchstart', function () {}, { passive: true });
    if (!isStandaloneApp()) return;   // fixed for the page's life; a Safari tab keeps its own Back
    const columns = document.querySelectorAll('.list-column, .reader-column');

    function onTouchStart(event) {
      start = null;
      if (event.touches.length !== 1 || !isMobileLayout()) return;
      const touch = event.touches[0];
      if (touch.clientX > EDGE_ZONE_PX) return;
      if (event.target.closest && event.target.closest(OWN_GESTURE_SELECTOR)) return;
      if (!visibleBackButton()) return;
      start = { x: touch.clientX, y: touch.clientY };
      event.preventDefault();
    }

    function onTouchEnd(event) {
      if (!start || !event.changedTouches.length) return;
      const touch = event.changedTouches[0];
      const dx = touch.clientX - start.x;
      const dy = touch.clientY - start.y;
      start = null;
      if (dx < SWIPE_MIN_DISTANCE_PX || Math.abs(dy) > dx * SWIPE_MAX_SLOPE) return;
      const back = visibleBackButton();
      if (back) back.click();
    }

    columns.forEach(function (column) {
      column.addEventListener('touchstart', onTouchStart, { passive: false });
      column.addEventListener('touchend', onTouchEnd, { passive: true });
      column.addEventListener('touchcancel', function () { start = null; }, { passive: true });
    });
  }

  attach();
})();
