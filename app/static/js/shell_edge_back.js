/*
 * Phone touch conveniences for the non-chat panes (Inbox, Library, Pulse).
 *
 *   - Right swipe from the left edge = the on-screen back button, in the
 *     installed home-screen app only (in a Safari tab that edge swipe is the
 *     browser's own Back, so it is left alone). The swipe is interactive
 *     (edge_swipe_drag.js): the reader (or list) follows the finger over the
 *     list (or folder pane) underneath; completing it clicks whichever back
 *     button is showing (#reader-back at stack level 2, #list-back at level 1),
 *     so the history model in app.js stays the single source of truth. Like the
 *     chat's edge swipe (chat_outer_pane.js), the edge touch is claimed so
 *     standalone iOS cannot run its own history Back from the same swipe too.
 *     Edge starts on a button, link, field, code or table are not tracked.
 *   - The same swipe starting anywhere else in the column (iOS 26's content-area
 *     back swipe) is not claimed at touchstart, so taps, scrolls and selection are
 *     untouched; it becomes a swipe only once it moves clearly rightward. It may
 *     start on a list row (rows are buttons): a tap is still a tap, and the drag
 *     engine swallows the click after a drag. Not from fields, iframes, or content
 *     scrolled away from its left edge (swipe_anywhere_rules.js).
 *     All these listeners sit only on the list and reader columns, and only in the
 *     home-screen app; the mid-screen tracker's touchmove is non-passive but
 *     returns at once unless a swipe is under way.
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
  // Touches that keep their normal meaning even at the screen edge.
  const OWN_GESTURE_SELECTOR = 'button, a, summary, input, textarea, select, pre, table, .chat-view';
  // Both panes sit under the tab bar (z 15, layout.css), which stays put while they slide.
  const COLUMN_FRONT_Z_INDEX = 3;
  const COLUMN_DIM_Z_INDEX = 2;
  const LEVEL_CHANGE_WAIT_MS = 600;

  // Per stack level: the pane that slides away, the one it uncovers, and the class that shows it.
  const LEVELS = {
    2: { backButton: 'reader-back', front: 'reader-column', back: 'list-column', peek: 'edge-swipe-peek-list' },
    1: { backButton: 'list-back', front: 'list-column', back: 'sidebar', peek: 'edge-swipe-peek-sidebar' },
  };

  function isMobileLayout() {
    return window.matchMedia('(max-width: 899px)').matches;
  }

  function isStandaloneApp() {
    return window.navigator.standalone === true || window.matchMedia('(display-mode: standalone)').matches;
  }

  function currentLevel(shell) {
    if (!shell || shell.classList.contains('chat-active')) return 0;
    if (shell.classList.contains('stack-level-2')) return 2;
    if (shell.classList.contains('stack-level-1')) return 1;
    return 0;
  }

  // The back button that is on screen right now, or null.
  function visibleBackButton(shell) {
    const level = LEVELS[currentLevel(shell)];
    const button = level ? document.getElementById(level.backButton) : null;
    return button && !button.hidden ? button : null;
  }

  // Calls done(true) once the shell has left `level` (reader-back lands on popstate, a frame or
  // more later), or done(false) at the deadline, so the drag engine slides the pane back.
  function whenLevelChanges(shell, level, done) {
    const deadline = Date.now() + LEVEL_CHANGE_WAIT_MS;
    function check() {
      if (currentLevel(shell) !== level) { done(true); return; }
      if (Date.now() > deadline) { done(false); return; }
      window.requestAnimationFrame(check);
    }
    check();
  }

  function attach() {
    document.addEventListener('touchstart', function () {}, { passive: true });
    if (!isStandaloneApp()) return;   // fixed for the page's life; a Safari tab keeps its own Back
    const shell = document.getElementById('app-shell');
    let swipeLevel = 0;
    let swipeBackButton = null;   // the button that was on screen when the drag began

    const swipe = {
      direction: 1,
      claimStart: true,
      shouldStart: function (touch, event) {
        if (!isMobileLayout() || touch.clientX > EDGE_ZONE_PX) return false;
        if (event.target.closest && event.target.closest(OWN_GESTURE_SELECTOR)) return false;
        return !!visibleBackButton(shell);
      },
      prepare: function () {
        swipeLevel = currentLevel(shell);
        swipeBackButton = visibleBackButton(shell);
        const level = LEVELS[swipeLevel];
        if (!level || !swipeBackButton) return null;
        shell.classList.add(level.peek);
        const front = document.getElementById(level.front);
        front.style.zIndex = String(COLUMN_FRONT_Z_INDEX);
        return {
          front: front,
          back: [document.getElementById(level.back)],
          dimZIndex: COLUMN_DIM_Z_INDEX,
          restore: function () {
            shell.classList.remove(level.peek);
            front.style.zIndex = '';
          },
        };
      },
      complete: function (done) {
        // Something else already moved the stack during the settle: that view is the one now showing.
        if (currentLevel(shell) !== swipeLevel) { done(true); return; }
        swipeBackButton.click();
        whenLevelChanges(shell, swipeLevel, done);
      },
      completeInstant: function () {
        const back = visibleBackButton(shell);
        if (back) back.click();
      },
    };

    const anywhere = window.MineruSwipeAnywhere;
    document.querySelectorAll('.list-column, .reader-column').forEach(function (column) {
      window.MineruEdgeSwipeDrag.track(column, swipe);
      window.MineruEdgeSwipeDrag.track(column, Object.assign({}, swipe, anywhere.ANYWHERE_SWIPE, {
        claimStart: false,
        shouldStart: function (touch, event) {
          if (!isMobileLayout() || touch.clientX <= EDGE_ZONE_PX) return false;
          return anywhere.canStartAnywhere(event, column, '.chat-view') && !!visibleBackButton(shell);
        },
        allowLock: anywhere.anywhereLockAllowed,
      }));
    });
  }

  attach();
})();
