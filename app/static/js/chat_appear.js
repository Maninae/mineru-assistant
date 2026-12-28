/*
 * Chat appear motion: a new row rises and fades in, and the rows above it glide up to make room.
 *
 * Only rows that arrive or are sent while the page is open move. The bulk renders (cached
 * history at boot, the first server batch, older chunks) never call in here: chat_events.js
 * checks `state.replaying` / `state.logTarget` first, so fast start stays instant.
 *
 * How a live append is used (chat_events.js appendRow, chat_owner_rows.js sendText):
 *   prepare()  before the append: remembers where the newest log row sits on screen.
 *   rise(row)  after the append: fade + small rise on that row (Web Animations API).
 * One animation frame later the coordinator has re-pinned the scroller to the bottom (or not),
 * so finishFrame() measures how far the remembered row moved and glides #chat-log and
 * #chat-pending from the old spot back to rest (the FLIP technique).
 *
 * - Script animations, not a CSS class: a pending row is MOVED from #chat-pending into
 *   #chat-log when its echo lands, and re-inserting a node restarts CSS animations
 *   (a second rise, a flicker). A Web Animation keeps running across the move, and
 *   `row.mineruAppeared` stops the echo from starting another one.
 * - `.chat-thread` is `overflow: clip` (chat_messages.css), so a rising or gliding row never
 *   adds scrollable overflow: scrollHeight, the bottom pin and the jump-to-latest distance
 *   stay exact mid-animation (otherwise the pin lands ~10 px low and snaps back).
 * - A batch of more than MAX_ANIMATED_ROWS_PER_FRAME rows (a catch-up after the phone
 *   slept), a hidden page, or prefers-reduced-motion: rows appear instantly, as before.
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
  // Sub-pixel moves are layout noise, not a shift worth animating.
  const MIN_GLIDE_PX = 0.5;

  const reducedMotionQuery = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

  // Per-frame bookkeeping; reset by finishFrame().
  let frame = null;      // { anchor, anchorLayoutTop, rises: [Animation], frameId }
  let glide = null;      // { animations: [Animation], targets: [Element] }

  function motionAllowed() {
    if (document.hidden) return false;
    if (reducedMotionQuery && reducedMotionQuery.matches) return false;
    return typeof Element !== 'undefined' && typeof Element.prototype.animate === 'function';
  }

  function glideTargets() {
    return [document.getElementById('chat-log'), document.getElementById('chat-pending')].filter(Boolean);
  }

  // Current glide offset (px) of the targets; 0 when no glide runs.
  function currentGlideOffset() {
    const log = document.getElementById('chat-log');
    if (!glide || !log) return 0;
    const transform = window.getComputedStyle(log).transform;
    if (!transform || transform === 'none') return 0;
    const parsed = new DOMMatrixReadOnly(transform);
    return parsed.m42;
  }

  function startFrame() {
    if (frame) return;
    const log = document.getElementById('chat-log');
    const anchor = log ? log.lastElementChild : null;
    frame = {
      anchor: anchor,
      // Layout position with the running glide taken out, so offsets compose.
      anchorLayoutTop: anchor ? anchor.getBoundingClientRect().top - currentGlideOffset() : 0,
      rises: [],
      frameId: window.requestAnimationFrame(finishFrame),
    };
  }

  /** Call before a live append: remembers where the newest log row is on screen. */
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

  function endGlide() {
    if (!glide) return;
    glide.animations.forEach(function (animation) { animation.cancel(); });
    glide = null;
  }

  function startGlide(fromOffsetPx) {
    const targets = glideTargets();
    const keyframes = [{ transform: 'translateY(' + fromOffsetPx + 'px)' }, { transform: 'none' }];
    const animations = targets.map(function (target) {
      return target.animate(keyframes, { duration: GLIDE_DURATION_MS, easing: EASE_OUT });
    });
    const started = { animations: animations, targets: targets };
    glide = started;
    animations[0].finished.then(function () {
      if (glide === started) endGlide();
    }).catch(function () { /* cancelled by a newer glide */ });
  }

  // One frame after the appends: the scroller is pinned (or not), so the shift is measurable.
  function finishFrame() {
    const done = frame;
    frame = null;
    if (!done) return;
    if (done.rises.length > MAX_ANIMATED_ROWS_PER_FRAME) {
      done.rises.forEach(function (animation) { animation.finish(); });
      endGlide();
      return;
    }
    // Only a fresh row earns a glide; a pending row moving into the log is not new content.
    if (!done.rises.length || !done.anchor || !done.anchor.isConnected) return;
    const runningOffset = currentGlideOffset();
    const newLayoutTop = done.anchor.getBoundingClientRect().top - runningOffset;
    // Start where the rows are drawn right now (old layout + running glide), end at rest.
    const fromOffset = done.anchorLayoutTop + runningOffset - newLayoutTop;
    const scroller = document.getElementById('chat-scroll');
    const limit = scroller ? scroller.clientHeight : window.innerHeight;
    endGlide();
    if (Math.abs(fromOffset) < MIN_GLIDE_PX || Math.abs(fromOffset) > limit) return;
    startGlide(fromOffset);
  }

  window.MineruChatAppear = { prepare: prepare, rise: rise };
})();
