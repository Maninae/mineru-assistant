/*
 * Chat appear motion: a new row rises and fades in, and the rows around it glide to their new
 * places instead of jumping.
 *
 * Only rows that arrive live (SSE) or are sent while the page is open move. Bulk renders
 * (cached history at boot, older cached chunks, the tail, catch-ups, history pages, imported
 * rows) never call in here: chat_events.js checks `state.replaying` / `state.logTarget`, and
 * chat_history.js inserts with insertBefore, so fast start stays instant.
 *
 * How a live append is used (chat_events.js appendRow, chat_owner_rows.js sendText):
 *   prepare()  before the change: records the layout position of every row near the viewport.
 *   rise(row)  after the append: fade + small rise on that row (Web Animations API).
 * One animation frame later the coordinator has re-pinned the scroller (or not), so
 * finishFrame() re-measures each recorded row and glides the ones that moved from where they
 * were drawn back to rest (per-row FLIP). Per row, not per container, because shifts are not
 * uniform: a confirmed send regroups the row above it (its time line hides, rows above move
 * down, rows below stay), a reply above a pending row moves only the rows above it, and rows
 * inserted at the top with a scroll correction do not move on screen at all.
 *
 * - Positions come from offsetTop - scrollTop (rows' offsetParent is .chat-stage, outside the
 *   scroller), so running rises and glides never pollute a measurement; a running glide's
 *   current offset is read from its eased progress and carried into the next one.
 * - Glides use `composite: 'add'`, so a row still rising keeps its rise underneath.
 * - A new row takes the shift of the nearest measured row above it, so a sent message comes up
 *   from under the composer together with the rows it pushes.
 * - Script animations, not a CSS class: a pending row is MOVED into #chat-log when its echo
 *   lands, and re-inserting a node restarts CSS animations; `row.mineruAppeared` stops a second
 *   rise. `.chat-thread` clips vertically (chat_messages.css) so motion never adds scrollable
 *   overflow (otherwise the bottom pin lands ~10 px low and snaps back).
 * - No glide unless the list ends at its bottom (a reader scrolled up or mid-flick is never
 *   moved). No motion for more than MAX_ANIMATED_ROWS_PER_FRAME new rows, on a hidden page,
 *   under prefers-reduced-motion, or for a frame older than MAX_FRAME_AGE_MS (rAF pauses
 *   while hidden); hiding the page settles every running animation.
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
  const AT_BOTTOM_SLACK_PX = 1;

  const reducedMotionQuery = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

  let frame = null;              // { startedAt, layoutTops: Map(row -> px), rises: [{row, animation}] }
  const glides = new Map();      // row -> { animation, fromPx }
  const runningRises = new Set();

  function motionAllowed() {
    if (document.hidden) return false;
    if (reducedMotionQuery && reducedMotionQuery.matches) return false;
    return typeof Element !== 'undefined' && typeof Element.prototype.animate === 'function';
  }

  function scrollerNode() { return document.getElementById('chat-scroll'); }

  // Every row in document order: the confirmed log, then the pending sends below it.
  function allRows() {
    const rows = [];
    ['chat-log', 'chat-pending'].forEach(function (id) {
      const container = document.getElementById(id);
      if (container) rows.push.apply(rows, Array.prototype.slice.call(container.children));
    });
    return rows;
  }

  // Where a row's top sits in the viewport by layout alone (no transforms).
  function layoutTop(row, scroller) { return row.offsetTop - scroller.scrollTop; }

  // The running glide's current offset on a row, from its eased progress; 0 when none runs.
  function glideOffset(row) {
    const running = glides.get(row);
    if (!running || !running.animation.effect) return 0;
    const progress = running.animation.effect.getComputedTiming().progress;
    return progress == null ? 0 : running.fromPx * (1 - progress);
  }

  function startFrame() {
    if (frame) return;
    const scroller = scrollerNode();
    const layoutTops = new Map();
    if (scroller) {
      // Rows within a screen of the viewport: anything a shift of up to one screen can bring into view.
      const reach = scroller.clientHeight;
      allRows().forEach(function (row) {
        const top = layoutTop(row, scroller);
        if (top + row.offsetHeight >= -reach && top <= 2 * reach) layoutTops.set(row, top);
      });
    }
    frame = { startedAt: Date.now(), layoutTops: layoutTops, rises: [] };
    window.requestAnimationFrame(finishFrame);
  }

  /** Call before a live change to the rows: records where they are. */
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
    runningRises.add(animation);
    animation.finished.then(function () { runningRises.delete(animation); }, function () { runningRises.delete(animation); });
    frame.rises.push({ row: row, animation: animation });
  }

  function glide(row, fromPx) {
    const running = glides.get(row);
    if (running) running.animation.cancel();
    glides.delete(row);
    if (Math.abs(fromPx) < MIN_GLIDE_PX) return;
    const animation = row.animate(
      [{ transform: 'translateY(' + fromPx + 'px)' }, { transform: 'translateY(0px)' }],
      { duration: GLIDE_DURATION_MS, easing: EASE_OUT, composite: 'add' });
    const entry = { animation: animation, fromPx: fromPx };
    glides.set(row, entry);
    animation.finished.then(function () {
      if (glides.get(row) === entry) glides.delete(row);
    }, function () { /* cancelled by a newer glide */ });
  }

  function listEndsAtBottom(scroller) {
    return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= AT_BOTTOM_SLACK_PX;
  }

  function settleEverything() {
    runningRises.forEach(function (animation) { animation.finish(); });
    glides.forEach(function (entry) { entry.animation.cancel(); });
    glides.clear();
  }

  // One frame after the change: the scroller is pinned (or not), so each row's shift is measurable.
  function finishFrame() {
    const done = frame;
    frame = null;
    if (!done) return;
    const scroller = scrollerNode();
    const stale = Date.now() - done.startedAt > MAX_FRAME_AGE_MS;
    if (done.rises.length > MAX_ANIMATED_ROWS_PER_FRAME || !motionAllowed() || stale || !scroller) {
      done.rises.forEach(function (entry) { entry.animation.finish(); });
      return;
    }
    if (!listEndsAtBottom(scroller)) return;
    const risen = new Set(done.rises.map(function (entry) { return entry.row; }));
    const limit = scroller.clientHeight;
    let shiftAbove = 0;   // layout shift of the nearest measured row above, for new rows
    allRows().forEach(function (row) {
      let shift;
      if (done.layoutTops.has(row)) {
        shift = done.layoutTops.get(row) - layoutTop(row, scroller);
        shiftAbove = shift;
      } else if (risen.has(row)) {
        shift = shiftAbove;
      } else {
        return;   // far from the viewport, or appeared without a rise
      }
      if (Math.abs(shift) < MIN_GLIDE_PX || Math.abs(shift) > limit) return;   // still, or a jump
      // Start where the row is drawn right now (old layout + running glide), end at rest.
      glide(row, shift + glideOffset(row));
    });
  }

  document.addEventListener('visibilitychange', function () {
    if (document.hidden) settleEverything();
  });

  window.MineruChatAppear = { prepare: prepare, rise: rise };
})();
