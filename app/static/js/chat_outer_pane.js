/*
 * Mobile way out of the chat: the chat has no tab bar on a phone, so Inbox,
 * Library and Pulse live one level up, in the folder pane (the sidebar at
 * mobile stack level 0). Three ways in and out:
 *
 *   - the "<" button at the left of the chat header opens the folder pane;
 *   - a right swipe that starts at the screen's left edge opens it, ONLY in
 *     the installed home-screen app (display-mode standalone). In a Safari tab
 *     that edge swipe is the browser's own Back gesture, so it is left alone.
 *     Standalone iOS can also run a history Back from the very edge, so the
 *     edge touch is claimed (non-passive touchstart + preventDefault) to keep
 *     one swipe from doing both; taps on buttons, links and sideways-scrolling
 *     code/tables near the edge are never claimed;
 *   - a left swipe on the folder pane, when it was opened from the chat and
 *     nothing else was opened since (URL still #chat), returns to the chat
 *     (tapping "Chat" in the pane does the same).
 *
 * Stateless apart from one flag; the coordinator (chat.js) does the actual
 * leave + stack-level change in onOpen. Desktop (>= 900px) never reacts.
 */
(function () {
  'use strict';

  const EDGE_ZONE_PX = 24;          // a swipe must start this close to the left edge
  const SWIPE_MIN_DISTANCE_PX = 60;
  const SWIPE_MAX_SLOPE = 0.6;      // |dy| / |dx| above this reads as a vertical scroll

  function isMobileLayout() {
    return window.matchMedia('(max-width: 899px)').matches;
  }

  function isStandaloneApp() {
    return window.navigator.standalone === true || window.matchMedia('(display-mode: standalone)').matches;
  }

  // Touches that must keep their normal meaning even at the screen edge.
  const OWN_GESTURE_SELECTOR = 'button, a, summary, input, textarea, pre, .chat-table-wrap, .chat-header, .chat-composer';

  function selectionIsActive() {
    const selection = window.getSelection ? window.getSelection() : null;
    return !!(selection && !selection.isCollapsed);
  }

  // Calls onSwipe(dx) once per single-finger touch that moved mostly sideways, or never.
  // claimStart: preventDefault the starting touch (non-passive), so the system gesture stays out.
  function trackHorizontalSwipe(target, shouldStart, onSwipe, claimStart) {
    let start = null;
    target.addEventListener('touchstart', function (event) {
      start = null;
      if (event.touches.length !== 1) return;
      const touch = event.touches[0];
      if (!shouldStart(touch, event)) return;
      start = { x: touch.clientX, y: touch.clientY };
      if (claimStart) event.preventDefault();
    }, { passive: !claimStart });
    target.addEventListener('touchend', function (event) {
      if (!start || !event.changedTouches.length) return;
      const touch = event.changedTouches[0];
      const dx = touch.clientX - start.x;
      const dy = touch.clientY - start.y;
      start = null;
      if (Math.abs(dx) < SWIPE_MIN_DISTANCE_PX || Math.abs(dy) > Math.abs(dx) * SWIPE_MAX_SLOPE) return;
      onSwipe(dx);
    }, { passive: true });
    target.addEventListener('touchcancel', function () { start = null; }, { passive: true });
  }

  function attach(options) {
    const { menuButton, chatView, sidebar, shell, composer, onOpen } = options;
    let openedFromChat = false;

    function open() {
      openedFromChat = true;
      onOpen();
    }

    menuButton.addEventListener('click', open);

    trackHorizontalSwipe(chatView, function (touch, event) {
      return isMobileLayout() && isStandaloneApp() && touch.clientX <= EDGE_ZONE_PX
        && !composer.contains(event.target) && !selectionIsActive()
        && !(event.target.closest && event.target.closest(OWN_GESTURE_SELECTOR));
    }, function (dx) {
      if (dx > 0) open();
    }, true);

    trackHorizontalSwipe(sidebar, function () {
      return isMobileLayout() && openedFromChat && location.hash === '#chat'
        && shell.classList.contains('stack-level-0') && !shell.classList.contains('chat-active');
    }, function (dx) {
      if (dx < 0 && window.MineruShell) window.MineruShell.switchTab('chat');
    });

    // Any return to the chat (swipe, the pane's Chat button, a deep link) ends the "from chat" trip.
    return { chatEntered: function () { openedFromChat = false; } };
  }

  window.MineruChatOuterPane = { attach };
})();
