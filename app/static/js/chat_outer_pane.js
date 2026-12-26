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
 * Both swipes are interactive (edge_swipe_drag.js): the chat follows the finger
 * over the folder pane and its tab bar, then completes or springs back. The
 * folder pane's swipe is not claimed at touchstart (the pane scrolls), so its
 * touchmove listener is the one non-passive one; it returns at once with no swipe.
 *
 * Stateless apart from one flag; the coordinator (chat.js) does the actual
 * leave + stack-level change in onOpen. Desktop (>= 900px) never reacts.
 */
(function () {
  'use strict';

  const EDGE_ZONE_PX = 24;          // a swipe must start this close to the left edge
  // The chat slides over the folder pane AND the tab bar (z 15, layout.css), so it sits above both.
  const CHAT_FRONT_Z_INDEX = 17;
  const CHAT_DIM_Z_INDEX = 16;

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

  function attach(options) {
    const { menuButton, chatView, sidebar, shell, composer, onOpen } = options;
    const tabbar = document.querySelector('.mobile-tabbar');
    const root = document.documentElement;
    let openedFromChat = false;

    function open() {
      openedFromChat = true;
      onOpen();
    }

    // Both swipes show the chat over the folder pane and its tab bar; only the direction differs.
    function chatOverFolderPane(restoreExtra) {
      shell.classList.add('edge-swipe-peek-sidebar');
      root.classList.add('edge-swipe-peek-tabbar');
      chatView.style.zIndex = String(CHAT_FRONT_Z_INDEX);
      return {
        front: chatView,
        back: tabbar ? [sidebar, tabbar] : [sidebar],
        dimZIndex: CHAT_DIM_Z_INDEX,
        restore: function () {
          shell.classList.remove('edge-swipe-peek-sidebar');
          root.classList.remove('edge-swipe-peek-tabbar');
          chatView.style.zIndex = '';
          if (restoreExtra) restoreExtra();
        },
      };
    }

    menuButton.addEventListener('click', open);

    window.MineruEdgeSwipeDrag.track(chatView, {
      direction: 1,
      claimStart: true,
      shouldStart: function (touch, event) {
        return isMobileLayout() && isStandaloneApp() && touch.clientX <= EDGE_ZONE_PX
          && !composer.contains(event.target) && !selectionIsActive()
          && !(event.target.closest && event.target.closest(OWN_GESTURE_SELECTOR));
      },
      prepare: function () { return shell.classList.contains('chat-active') ? chatOverFolderPane(null) : null; },
      complete: function (done) { open(); done(!shell.classList.contains('chat-active')); },
      completeInstant: open,
    });

    window.MineruEdgeSwipeDrag.track(sidebar, {
      direction: -1,
      claimStart: false,
      shouldStart: function () {
        return isMobileLayout() && openedFromChat && location.hash === '#chat'
          && shell.classList.contains('stack-level-0') && !shell.classList.contains('chat-active');
      },
      prepare: function () {
        if (!window.MineruShell) return null;
        // The hidden chat lost its scroll offset; show the newest messages as it slides in.
        chatView.hidden = false;
        const scroller = chatView.querySelector('.chat-scroll');
        if (scroller) scroller.scrollTop = scroller.scrollHeight;
        return chatOverFolderPane(function () {
          if (!shell.classList.contains('chat-active')) chatView.hidden = true;
        });
      },
      complete: function (done) { window.MineruShell.switchTab('chat'); done(shell.classList.contains('chat-active')); },
      completeInstant: function () { if (window.MineruShell) window.MineruShell.switchTab('chat'); },
    });

    // Any return to the chat (swipe, the pane's Chat button, a deep link) ends the "from chat" trip.
    return { chatEntered: function () { openedFromChat = false; } };
  }

  window.MineruChatOuterPane = { attach };
})();
