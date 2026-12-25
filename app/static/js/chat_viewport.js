/*
 * iOS keyboard handling for the full-height chat view (mobile only).
 *
 * iOS Safari never shrinks the layout viewport for the keyboard; only the
 * visual viewport shrinks (and may pan: offsetTop > 0). So while the composer
 * has focus, the fixed chat view is ALWAYS sized to visualViewport.height and
 * moved down by visualViewport.offsetTop: header at the top, composer right on
 * the keyboard, no page scroll. With no on-screen keyboard those numbers equal
 * the plain layout, so the sizing needs no "is a keyboard up" guess.
 *
 * - In an installed home-screen app, window.innerHeight shrinks WITH the
 *   keyboard (WebKit bug 218983), so "innerHeight - vv.height" stays near 0.
 *   The keyboard test therefore compares against a baseline height measured
 *   while no composer field is focused.
 *
 * - Sync runs ONLY while the composer is focused. iOS 26 can leave
 *   visualViewport.offsetTop/height stale after the keyboard closes
 *   (Apple forums thread 800125), so on blur we drop every inline size and
 *   fall back to the plain CSS layout instead of trusting the stale numbers.
 * - `html.chat-kb` is set while the keyboard is really up (viewport noticeably
 *   shorter than that baseline): CSS drops the composer's bottom safe-area pad.
 * - The message list keeps its distance from the bottom across every resize
 *   (keyboard open/close, composer growth), so nothing jumps.
 * - Telegram-style dismiss (phone layout, composer focused): a clear downward
 *   drag on the message list, or a plain tap on it (bubble text included),
 *   blurs the composer, which closes the keyboard. Listeners are passive, so
 *   the native scroll still happens; an upward drag (towards newer messages)
 *   never dismisses, nor does the tap that stops a flick. Taps on controls,
 *   links and code keep their meaning.
 */
(function () {
  'use strict';

  // A viewport this much shorter than the window means a keyboard, not browser chrome.
  const KEYBOARD_MIN_HEIGHT_PX = 120;
  const BLUR_SETTLE_DELAYS_MS = [0, 120, 400];
  // Keyboard dismiss: a drag this far down, mostly vertical, closes the keyboard.
  const DISMISS_DRAG_MIN_PX = 36;
  const DISMISS_MAX_SLOPE = 0.6;          // |dx| / dy above this reads as a sideways swipe
  const TAP_MAX_MOVE_PX = 10;
  const TAP_MAX_DURATION_MS = 350;       // shorter than a long press
  // A touch this soon after a scroll is stopping a flick, not tapping.
  const SCROLL_STOP_WINDOW_MS = 150;
  const LEFT_EDGE_ZONE_PX = 24;          // chat_outer_pane.js owns touches that start here
  // A tap on these keeps its own meaning; a tap anywhere else in the list (bubble text included) dismisses.
  const TAP_KEEPS_KEYBOARD_SELECTOR = 'button, a, summary, input, textarea, pre, code, .chat-table-wrap';

  // A selection in the message list (text being selected), ignoring one inside the composer.
  function listSelectionIsActive(scroller) {
    const selection = window.getSelection ? window.getSelection() : null;
    return !!(selection && !selection.isCollapsed && scroller.contains(selection.anchorNode));
  }

  // Blurs the focused composer field on a downward drag or a plain tap on the list.
  // isComposerFocused / isMobileLayout / lastScrollAt are the viewport's own state, passed in.
  function attachKeyboardDismiss(scroller, isComposerFocused, isMobileLayout, lastScrollAt) {
    let start = null;

    function blurComposer() {
      const active = document.activeElement;
      if (active && typeof active.blur === 'function') active.blur();
    }

    scroller.addEventListener('touchstart', function (event) {
      start = null;
      if (event.touches.length !== 1 || !isComposerFocused() || !isMobileLayout()) return;
      const touch = event.touches[0];
      // The left-edge swipe claims (preventDefaults) its touch, so the list would not scroll under it.
      if (event.defaultPrevented || touch.clientX <= LEFT_EDGE_ZONE_PX) return;
      start = { x: touch.clientX, y: touch.clientY, time: Date.now(), target: event.target,
        moved: Date.now() - lastScrollAt() < SCROLL_STOP_WINDOW_MS };
    }, { passive: true });

    scroller.addEventListener('touchmove', function (event) {
      if (!start || event.touches.length !== 1) { start = null; return; }
      const touch = event.touches[0];
      const dx = touch.clientX - start.x;
      const dy = touch.clientY - start.y;
      if (Math.abs(dx) > TAP_MAX_MOVE_PX || Math.abs(dy) > TAP_MAX_MOVE_PX) start.moved = true;
      if (dy >= DISMISS_DRAG_MIN_PX && Math.abs(dx) <= dy * DISMISS_MAX_SLOPE && !listSelectionIsActive(scroller)) {
        start = null;
        blurComposer();
      }
    }, { passive: true });

    scroller.addEventListener('touchend', function (event) {
      const began = start;
      start = null;
      if (!began || began.moved || !event.changedTouches.length) return;
      if (Date.now() - began.time > TAP_MAX_DURATION_MS || listSelectionIsActive(scroller)) return;
      const target = began.target;
      if (target && target.closest && target.closest(TAP_KEEPS_KEYBOARD_SELECTOR)) return;
      if (isComposerFocused()) blurComposer();
    }, { passive: true });

    scroller.addEventListener('touchcancel', function () { start = null; }, { passive: true });
  }

  function attach(viewElement, composerElements, scroller) {
    const vv = window.visualViewport;
    let focused = false;
    let frame = 0;
    let distanceFromBottom = 0;
    // Tallest viewport seen with no composer field focused, per layout width: it only grows
    // (a keyboard mid-close never lowers it) and starts over on rotation (width change).
    let baselineHeight = 0;
    let baselineWidth = 0;
    let touching = false;
    let lastScrollAt = 0;

    function measureBaseline() {
      const width = window.innerWidth || 0;
      const height = Math.max(window.innerHeight || 0, document.documentElement.clientHeight || 0,
        vv ? vv.height : 0);
      if (width !== baselineWidth) {
        baselineWidth = width;
        baselineHeight = height;
        return;
      }
      baselineHeight = Math.max(baselineHeight, height);
    }
    measureBaseline();

    function rememberScroll() {
      distanceFromBottom = Math.max(0, scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop);
    }

    function restoreScroll() {
      scroller.scrollTop = scroller.scrollHeight - scroller.clientHeight - distanceFromBottom;
    }

    scroller.addEventListener('scroll', function () {
      lastScrollAt = Date.now();
      rememberScroll();
    }, { passive: true });
    // Never write scrollTop under a finger or a flick (a drag-dismiss resizes mid-gesture):
    // it jumps the content and kills iOS momentum. The scroll listener re-learns the distance.
    scroller.addEventListener('touchstart', function () { touching = true; }, { passive: true });
    scroller.addEventListener('touchend', function () { touching = false; }, { passive: true });
    scroller.addEventListener('touchcancel', function () { touching = false; }, { passive: true });
    if (typeof ResizeObserver === 'function') {
      // Fires for keyboard resizes, composer growth and new content alike;
      // content growth is handled by the coordinator, which re-pins first.
      new ResizeObserver(function () {
        if (touching || Date.now() - lastScrollAt < SCROLL_STOP_WINDOW_MS) return;
        restoreScroll();
      }).observe(scroller);
    }

    function isMobileLayout() {
      return window.matchMedia('(max-width: 899px)').matches;
    }

    function apply() {
      frame = 0;
      if (!vv) return;
      if (!focused) {
        measureBaseline();   // rotation, browser chrome: re-learn the keyboard-free height
        return;
      }
      if (!isMobileLayout()) return;
      const keyboardUp = baselineHeight - vv.height > KEYBOARD_MIN_HEIGHT_PX;
      document.documentElement.classList.toggle('chat-kb', keyboardUp);
      viewElement.style.height = vv.height + 'px';
      viewElement.style.transform = vv.offsetTop ? 'translateY(' + vv.offsetTop + 'px)' : '';
    }

    function schedule() {
      if (!frame) frame = window.requestAnimationFrame(apply);
    }

    function reset() {
      document.documentElement.classList.remove('chat-kb');
      viewElement.style.height = '';
      viewElement.style.transform = '';
      // Undo any pan iOS left behind; the document itself never scrolls here.
      if (window.scrollY || window.scrollX) window.scrollTo(0, 0);
    }

    function onFocusIn() {
      if (!focused && !document.documentElement.classList.contains('chat-kb')) measureBaseline();
      focused = true;
      schedule();
    }

    function onFocusOut() {
      focused = false;
      // Tapping from one composer field to another fires out then in; re-check after settle.
      BLUR_SETTLE_DELAYS_MS.forEach(function (delay) {
        window.setTimeout(function () { if (!focused) reset(); }, delay);
      });
    }

    composerElements.forEach(function (field) {
      field.addEventListener('focus', onFocusIn);
      field.addEventListener('blur', onFocusOut);
    });
    attachKeyboardDismiss(scroller, function () { return focused; }, isMobileLayout,
      function () { return lastScrollAt; });
    if (vv) {
      vv.addEventListener('resize', schedule);
      vv.addEventListener('scroll', schedule);
    }

    return {
      // Called by the coordinator before/after it appends content.
      isNearBottom: function (slackPx) { return distanceFromBottom <= (slackPx || 48); },
      pinToBottom: function () {
        distanceFromBottom = 0;
        restoreScroll();
      },
      keepPosition: restoreScroll,
      remember: rememberScroll,
      reset: reset,
    };
  }

  window.MineruChatViewport = { attach };
})();
