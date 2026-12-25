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
 */
(function () {
  'use strict';

  // A viewport this much shorter than the window means a keyboard, not browser chrome.
  const KEYBOARD_MIN_HEIGHT_PX = 120;
  const BLUR_SETTLE_DELAYS_MS = [0, 120, 400];

  function attach(viewElement, composerElements, scroller) {
    const vv = window.visualViewport;
    let focused = false;
    let frame = 0;
    let distanceFromBottom = 0;
    // Tallest viewport seen with no composer field focused, per layout width: it only grows
    // (a keyboard mid-close never lowers it) and starts over on rotation (width change).
    let baselineHeight = 0;
    let baselineWidth = 0;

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

    scroller.addEventListener('scroll', rememberScroll, { passive: true });
    if (typeof ResizeObserver === 'function') {
      // Fires for keyboard resizes, composer growth and new content alike;
      // content growth is handled by the coordinator, which re-pins first.
      new ResizeObserver(function () { restoreScroll(); }).observe(scroller);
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
