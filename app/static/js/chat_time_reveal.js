/*
 * Swipe left on the chat to see message times (iMessage style), touch screens only.
 *
 * Times are not drawn under bubbles; each message row carries a `.chat-stamp` just past its right
 * edge, clipped by the thread (chat_messages.css). A leftward drag translates the confirmed log AND
 * the pending sends below it (#chat-pending: just sent, or failed), every bubble included, following
 * the finger with a rubber band capped at REVEAL_MAX_PX, so the stamps slide in at the right edge.
 * Letting go springs everything back. State classes sit on the thread, which never moves (it is the
 * clipping box): `chat-revealing` shows the stamps, `chat-reveal-settling` runs the spring.
 *
 *   attach({scroller, thread, layers: [log, pending]}) -> {reset()}
 *
 * - Direction lock: nothing happens until the finger moves LOCK_DISTANCE_PX. A move that is not
 *   clearly leftward (|dx| > AXIS_RATIO x |dy|) is a scroll and is left alone for the rest of the
 *   touch; a locked reveal cancels its touchmoves so the list cannot scroll at the same time (if
 *   iOS has already made the move uncancelable, a scroll won the race: the reveal steps aside).
 *   Rightward drags belong to the folder-pane swipe (chat_outer_pane.js) and are never touched.
 * - Not from: the left-edge strip (the folder-pane swipe), the right-edge strip in a Safari tab
 *   (Safari's own Forward swipe), fields, an open long-press menu, the photo viewer, a bubble in
 *   select-text mode, a zoomed page, a touch that rested like a long press, or anything that can
 *   still scroll further left (a wide code block or table scrolls first, then the reveal starts).
 * - Paint: the CSS `translate` property only, once per animation frame (composited). It composes
 *   with the `transform` chat_appear.js animates on rows, and moves no layout, so scroll metrics,
 *   history paging and the appear motion's measurements are unaffected.
 * - Release: a 340 ms spring with a small overshoot; prefers-reduced-motion gets a plain 160 ms
 *   ease-out (chat_messages.css). After a reveal the click is swallowed (no link opens).
 * - A second finger, touchcancel or a hidden page springs back.
 */
(function () {
  'use strict';

  const REVEAL_MAX_PX = 64;            // mirrored by --chat-reveal-px in chat_messages.css
  const FOLLOW_LINEAR_FRACTION = 0.6;  // 1:1 with the finger up to this share of the cap, then resists
  const LOCK_DISTANCE_PX = 10;
  const AXIS_RATIO = 1.5;
  const LEFT_EDGE_ZONE_PX = 24;        // chat_outer_pane.js owns touches that start here
  const RIGHT_EDGE_ZONE_PX = 20;       // Safari's Forward swipe (browser tab only)
  const LONG_PRESS_REST_MS = 350;      // a touch that rested this long before moving is a press
  const SETTLE_FALLBACK_MS = 500;
  const ZOOMED_SCALE = 1.01;
  const SKIP_SELECTOR = 'input, textarea, select, [contenteditable], iframe, embed, video, '
    + '.chat-selectable, .chat-action-menu, .chat-action-backdrop, .chat-viewer';

  function isTouchScreen() {
    return window.matchMedia('(hover: none) and (pointer: coarse)').matches;
  }

  function isStandaloneApp() {
    return window.navigator.standalone === true || window.matchMedia('(display-mode: standalone)').matches;
  }

  // Finger travel -> log offset: linear, then an exponential approach to the cap (smooth join).
  function rubberBand(travelPx) {
    const linear = REVEAL_MAX_PX * FOLLOW_LINEAR_FRACTION;
    if (travelPx <= linear) return Math.max(0, travelPx);
    const room = REVEAL_MAX_PX - linear;
    return linear + room * (1 - Math.exp(-(travelPx - linear) / room));
  }

  // True when something under the finger can still scroll left-to-right content into view.
  function canScrollFurtherRight(node, boundary) {
    for (let el = node; el && el !== boundary && el.nodeType === 1; el = el.parentElement) {
      if (el.scrollWidth > el.clientWidth + 1 && el.scrollLeft + el.clientWidth < el.scrollWidth - 1) {
        const overflowX = window.getComputedStyle(el).overflowX;
        if (overflowX === 'auto' || overflowX === 'scroll') return true;
      }
    }
    return false;
  }

  function canStart(event, scroller) {
    if (!isTouchScreen() || event.touches.length !== 1) return false;
    if (window.visualViewport && window.visualViewport.scale > ZOOMED_SCALE) return false;
    const target = event.target;
    if (!target || !target.closest || target.closest(SKIP_SELECTOR)) return false;
    if (document.querySelector('.chat-action-menu')) return false;
    const selection = window.getSelection ? window.getSelection() : null;
    if (selection && !selection.isCollapsed) return false;
    const x = event.touches[0].clientX;
    if (x < LEFT_EDGE_ZONE_PX) return false;
    if (!isStandaloneApp() && x > window.innerWidth - RIGHT_EDGE_ZONE_PX) return false;
    return true;
  }

  function attach(options) {
    const scroller = options.scroller;
    const thread = options.thread;
    const layers = options.layers.filter(Boolean);
    const lead = layers[0];   // its transitionend ends the spring; the others move in step
    let touch = null;      // {x, y, startedAt, axis: '' | 'x' | 'y', offset}
    let frame = 0;
    let releaseFrame = 0;
    let settleTimer = 0;

    function setOffset(value) {
      layers.forEach(function (layer) { layer.style.translate = value; });
    }

    function paint() {
      frame = 0;
      if (touch && touch.axis === 'x') setOffset((-touch.offset).toFixed(1) + 'px 0');
    }

    function finishSettle() {
      window.clearTimeout(settleTimer);
      settleTimer = 0;
      if (releaseFrame) { window.cancelAnimationFrame(releaseFrame); releaseFrame = 0; }
      lead.removeEventListener('transitionend', onSettled);
      thread.classList.remove('chat-reveal-settling', 'chat-revealing');
      setOffset('');
    }

    function onSettled(event) {
      if (event.target === lead && event.propertyName === 'translate') finishSettle();
    }

    // Spring back from wherever the layers are now.
    function release() {
      if (frame) { window.cancelAnimationFrame(frame); frame = 0; }
      if (!thread.classList.contains('chat-revealing')) return;
      thread.classList.add('chat-reveal-settling');
      lead.addEventListener('transitionend', onSettled);
      settleTimer = window.setTimeout(finishSettle, SETTLE_FALLBACK_MS);
      // Next frame, so the transition starts from the painted offset rather than jumping.
      releaseFrame = window.requestAnimationFrame(function () { releaseFrame = 0; setOffset('0px 0'); });
    }

    function lock() {
      finishSettle();   // a new drag during a spring-back takes over from the start
      thread.classList.add('chat-revealing');
    }

    scroller.addEventListener('touchstart', function (event) {
      if (touch && touch.axis === 'x') release();
      touch = null;
      if (!canStart(event, scroller)) return;
      const point = event.touches[0];
      touch = { x: point.clientX, y: point.clientY, startedAt: Date.now(), axis: '', offset: 0,
        target: event.target };
    }, { passive: true });

    // Non-passive so a locked reveal can stop the list scrolling; returns at once otherwise.
    scroller.addEventListener('touchmove', function (event) {
      if (!touch || touch.axis === 'y') return;
      if (event.touches.length !== 1) { release(); touch = null; return; }
      const point = event.touches[0];
      const dx = point.clientX - touch.x;
      const dy = point.clientY - touch.y;
      if (!touch.axis) {
        if (Math.abs(dx) <= LOCK_DISTANCE_PX && Math.abs(dy) <= LOCK_DISTANCE_PX) return;
        const leftward = dx < 0 && Math.abs(dx) > Math.abs(dy) * AXIS_RATIO;
        const rested = Date.now() - touch.startedAt > LONG_PRESS_REST_MS;
        // Not cancelable: iOS already began scrolling this touch, so the scroll keeps it.
        if (!leftward || rested || !event.cancelable || canScrollFurtherRight(touch.target, scroller)) {
          touch.axis = 'y';
          return;
        }
        touch.axis = 'x';
        // Measured from where the lock happened, so the log starts moving from 0, not with a jump.
        touch.x = point.clientX;
        lock();
      }
      if (!event.cancelable) { touch.axis = 'y'; release(); return; }   // iOS is already scrolling
      event.preventDefault();
      touch.offset = rubberBand(touch.x - point.clientX);
      if (!frame) frame = window.requestAnimationFrame(paint);
    }, { passive: false });

    scroller.addEventListener('touchend', function (event) {
      const current = touch;
      if (event.touches.length) return;   // another finger is still down
      touch = null;
      if (!current || current.axis !== 'x') return;
      event.preventDefault();   // a reveal is not a tap: no link or button under the finger fires
      release();
    }, { passive: false });

    scroller.addEventListener('touchcancel', function () {
      if (touch && touch.axis === 'x') release();
      touch = null;
    }, { passive: true });

    function reset() {
      touch = null;
      if (frame) { window.cancelAnimationFrame(frame); frame = 0; }
      finishSettle();
    }

    document.addEventListener('visibilitychange', function () { if (document.hidden) reset(); });
    return { reset: reset };
  }

  window.MineruChatTimeReveal = { attach, rubberBand, REVEAL_MAX_PX };
})();
