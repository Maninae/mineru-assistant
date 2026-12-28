/*
 * Chat appear motion: a new row rises and fades in, and the rows above it glide up to make room.
 *
 * Only rows that arrive live (SSE) or are sent while the page is open move. Bulk renders
 * (cached history at boot, older cached chunks, the tail, catch-ups, history pages, imported
 * rows) never call in here: chat_events.js checks `state.replaying` / `state.logTarget`, and
 * chat_history.js inserts with insertBefore, so fast start stays instant.
 *
 * How a live append is used (chat_events.js appendRow, chat_owner_rows.js sendText):
 *   prepare()  before the append: remembers where #chat-log and #chat-pending sit on screen.
 *   rise(row)  after the append: fade + small rise on that row (Web Animations API).
 * One animation frame later the coordinator has re-pinned the scroller to the bottom (or not),
 * so finishFrame() measures how far each container moved and glides it from its old spot back
 * to rest (the FLIP technique). Each container gets its own offset: a reply landing in the log
 * pushes the log up while a pending row below it stays put.
 *
 * - Script animations, not a CSS class: a pending row is MOVED from #chat-pending into
 *   #chat-log when its echo lands, and re-inserting a node restarts CSS animations
 *   (a second rise, a flicker). A Web Animation keeps running across the move, and
 *   `row.mineruAppeared` stops the echo from starting another one.
 * - `.chat-thread` clips vertically (chat_messages.css), so a rising or gliding row never adds
 *   scrollable overflow: scrollHeight, the bottom pin and the jump-to-latest distance stay
 *   exact mid-animation (otherwise the pin lands ~10 px low and snaps back).
 * - The glide runs only when the list ends at its bottom: a reader scrolled up (or mid-flick)
 *   gets the row without the list moving under their finger.
 * - No motion for more than MAX_ANIMATED_ROWS_PER_FRAME rows in one frame, on a hidden page,
 *   under prefers-reduced-motion, or for a frame that outlived MAX_FRAME_AGE_MS (rAF pauses
 *   while the page is hidden, so a frame can wake up long after its measurement).
 */
(function () {
  'use strict';

  const RISE_DURATION_MS = 300;
  const GLIDE_DURATION_MS = 340;
  // Decelerating ease-out, no overshoot: ~30% of the travel in the first 33 ms, settled by ~250 ms.
  const EASE_OUT = 'cubic-bezier(0.2, 0.6, 0.2, 1)';
  const RISE_OFFSET_PX = 10;
  const RISE_START_SCALE = 0.96;
  const MAX_ANIMATED_ROWS_PER_FRAME = 3;
  const MAX_FRAME_AGE_MS = 250;
  // Sub-pixel moves are layout noise, not a shift worth animating.
  const MIN_GLIDE_PX = 0.5;
  // Within this of the bottom counts as "the list ends at its bottom".
  const AT_BOTTOM_SLACK_PX = 1;

  const reducedMotionQuery = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

  let frame = null;              // { startedAt, before: [{target, layoutTop}], rises: [Animation] }
  const glides = new Map();      // target element -> its running glide Animation

  function motionAllowed() {
    if (document.hidden) return false;
    if (reducedMotionQuery && reducedMotionQuery.matches) return false;
    return typeof Element !== 'undefined' && typeof Element.prototype.animate === 'function';
  }

  function glideTargets() {
    return [document.getElementById('chat-log'), document.getElementById('chat-pending')].filter(Boolean);
  }

  // The target's running glide offset (px), read from its animated transform; 0 when none runs.
  function glideOffset(target) {
    if (!glides.has(target)) return 0;
    const transform = window.getComputedStyle(target).transform;
    if (!transform || transform === 'none') return 0;
    return new DOMMatrixReadOnly(transform).m42;
  }

  // Screen top of the target with its running glide taken out, so offsets compose.
  function layoutTop(target) {
    return target.getBoundingClientRect().top - glideOffset(target);
  }

  function startFrame() {
    if (frame) return;
    frame = {
      startedAt: Date.now(),
      before: glideTargets().map(function (target) { return { target: target, layoutTop: layoutTop(target) }; }),
      rises: [],
    };
    window.requestAnimationFrame(finishFrame);
  }

  /** Call before a live append: remembers where the row containers are on screen. */
  function prepare() {
    if (!motionAllowed()) return;
    startFrame();
  }

  /** Call after a live append: fades the row up into place, once per row. */
  function rise(row) {
    if (!row || row.mineruAppeared) return;
    row.mineruAppeared = true;   // an echo re-appending this node must not rise it again
    if (!motionAllowed()) return;
    startFrame();
    const from = 'translateY(' + RISE_OFFSET_PX + 'px) scale(' + RISE_START_SCALE + ')';
    const animation = row.animate(
      [{ opacity: 0, transform: from }, { opacity: 1, transform: 'none' }],
      { duration: RISE_DURATION_MS, easing: EASE_OUT });
    frame.rises.push(animation);
  }

  function glide(target, fromOffsetPx) {
    const running = glides.get(target);
    if (running) running.cancel();
    glides.delete(target);
    if (Math.abs(fromOffsetPx) < MIN_GLIDE_PX) return;
    const animation = target.animate(
      [{ transform: 'translateY(' + fromOffsetPx + 'px)' }, { transform: 'none' }],
      { duration: GLIDE_DURATION_MS, easing: EASE_OUT });
    glides.set(target, animation);
    animation.finished.then(function () {
      if (glides.get(target) === animation) glides.delete(target);
    }).catch(function () { /* cancelled by a newer glide */ });
  }

  function listEndsAtBottom(scroller) {
    return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= AT_BOTTOM_SLACK_PX;
  }

  // One frame after the appends: the scroller is pinned (or not), so each shift is measurable.
  function finishFrame() {
    const done = frame;
    frame = null;
    if (!done) return;
    const tooMany = done.rises.length > MAX_ANIMATED_ROWS_PER_FRAME;
    if (tooMany || !motionAllowed() || Date.now() - done.startedAt > MAX_FRAME_AGE_MS) {
      done.rises.forEach(function (animation) { animation.finish(); });
      return;
    }
    // Only a fresh row earns a glide; a pending row moving into the log is not new content.
    const scroller = document.getElementById('chat-scroll');
    if (!done.rises.length || !scroller || !listEndsAtBottom(scroller)) return;
    done.before.forEach(function (entry) {
      if (!entry.target.isConnected) return;
      // Start where the rows are drawn right now (old layout + running glide), end at rest.
      const fromOffset = entry.layoutTop + glideOffset(entry.target) - layoutTop(entry.target);
      if (Math.abs(fromOffset) > scroller.clientHeight) return;   // a jump, not a step
      glide(entry.target, fromOffset);
    });
  }

  window.MineruChatAppear = { prepare: prepare, rise: rise };
})();
