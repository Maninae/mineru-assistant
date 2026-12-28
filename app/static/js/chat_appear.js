/*
 * Chat appear motion: a new row rises and fades in, and the rows around it glide to their new
 * places instead of jumping.
 *
 * Only rows that arrive live (SSE) or are sent while the page is open move. Bulk renders
 * (cached history at boot, older cached chunks, the tail, catch-ups, history pages, imported
 * rows) never call in here: chat_events.js checks `state.replaying` / `state.logTarget`, and
 * chat_history.js inserts with insertBefore, so fast start stays instant.
 *
 * How a live change is used (chat_events.js appendRow and user_msg, chat_owner_rows.js sendText):
 *   prepare()  before the first DOM change: records the layout top of every row near the viewport.
 *   rise(row)  after the append: fade + small rise on that row (Web Animations API).
 * One animation frame later the coordinator has re-pinned the scroller (or not), so
 * finishFrame() re-measures each recorded row and glides the ones that moved from where they
 * are drawn back to rest (per-row FLIP). Per row, not per container, because shifts are not
 * uniform: a confirmed send regroups the row above it (its time line hides, rows above move
 * down, rows below stay), a reply above a pending row moves only the rows above it, and rows
 * inserted at the top with a scroll correction do not move on screen at all.
 *
 * - Positions come from offsetTop - scrollTop (rows' offsetParent is .chat-stage, outside the
 *   scroller), so running animations never pollute a measurement.
 * - One motion animation per row, plain (non-additive) so it stays on the compositor. A row
 *   that must move while it is already moving restarts from its current computed transform
 *   and opacity with the new shift in front: `translateY(shift) <current>` -> rest.
 * - A new row takes the shift of the nearest measured row below it (a reply above a pending
 *   send rises in place) or, with none below, above it (a sent message comes up from under the
 *   composer with the rows it pushes).
 * - Script animations, not a CSS class: a pending row is MOVED into #chat-log when its echo
 *   lands, and re-inserting a node restarts CSS animations; `row.mineruAppeared` stops a second
 *   rise. `.chat-thread` clips vertically (chat_messages.css) so motion never adds scrollable
 *   overflow (otherwise the bottom pin lands ~10 px low and snaps back).
 * - No glide unless the list ends at its bottom (a reader scrolled up or mid-flick is never
 *   moved). No motion for more than MAX_ANIMATED_ROWS_PER_FRAME new rows, on a hidden page,
 *   under prefers-reduced-motion, or for a frame older than MAX_FRAME_AGE_MS (rAF pauses
 *   while hidden); hiding the page or turning reduced motion on settles every running motion.
 */
(function () {
  'use strict';

  const MOTION_DURATION_MS = 320;
  // Decelerating ease-out, no overshoot: ~30% of the travel in the first 33 ms, settled by ~250 ms.
  const EASE_OUT = 'cubic-bezier(0.2, 0.6, 0.2, 1)';
  const RISE_START_TRANSFORM = 'translateY(10px) scale(0.96)';
  const MAX_ANIMATED_ROWS_PER_FRAME = 3;
  const MAX_FRAME_AGE_MS = 250;
  // offsetTop is whole pixels while row heights are fractional: a 1 px reading is rounding noise.
  const MIN_GLIDE_PX = 1.5;
  const AT_BOTTOM_SLACK_PX = 1;

  const reducedMotionQuery = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

  let frame = null;              // { startedAt, layoutTops: Map(row -> px), risen: Set(row) }
  const motions = new Map();     // row -> its one running Animation (a rise or a glide)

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
    frame = { startedAt: Date.now(), layoutTops: layoutTops, risen: new Set() };
    window.requestAnimationFrame(finishFrame);
  }

  // Runs `keyframes` as the row's one motion, replacing any running one.
  function setMotion(row, keyframes) {
    const running = motions.get(row);
    if (running) running.cancel();
    const animation = row.animate(keyframes, { duration: MOTION_DURATION_MS, easing: EASE_OUT });
    motions.set(row, animation);
    animation.finished.then(function () {
      if (motions.get(row) === animation) motions.delete(row);
    }, function () { /* replaced by a newer motion */ });
  }

  /** Call before the first live change to the rows in an event: records where they are. */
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
    setMotion(row, [{ opacity: 0, transform: RISE_START_TRANSFORM }, { opacity: 1, transform: 'none' }]);
    frame.risen.add(row);
  }

  function listEndsAtBottom(scroller) {
    return scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= AT_BOTTOM_SLACK_PX;
  }

  function settleEverything() {
    motions.forEach(function (animation) { animation.finish(); });
    motions.clear();
  }

  // Shift per row this frame: measured rows by their layout move, new rows from a neighbour.
  function measureShifts(done, scroller) {
    const rows = allRows();
    const shifts = rows.map(function (row) {
      return done.layoutTops.has(row) ? done.layoutTops.get(row) - layoutTop(row, scroller) : null;
    });
    return rows.map(function (row, index) {
      if (shifts[index] !== null) return { row: row, shift: shifts[index] };
      if (!done.risen.has(row)) return null;   // far from the viewport, or appeared without a rise
      for (let below = index + 1; below < rows.length; below += 1) {
        if (shifts[below] !== null) return { row: row, shift: shifts[below] };
      }
      for (let above = index - 1; above >= 0; above -= 1) {
        if (shifts[above] !== null) return { row: row, shift: shifts[above] };
      }
      return { row: row, shift: 0 };
    }).filter(Boolean);
  }

  // One frame after the change: the scroller is pinned (or not), so each row's shift is measurable.
  function finishFrame() {
    const done = frame;
    frame = null;
    if (!done) return;
    const scroller = scrollerNode();
    const stale = Date.now() - done.startedAt > MAX_FRAME_AGE_MS;
    if (done.risen.size > MAX_ANIMATED_ROWS_PER_FRAME || !motionAllowed() || stale || !scroller) {
      done.risen.forEach(function (row) { const running = motions.get(row); if (running) running.finish(); });
      return;
    }
    if (!listEndsAtBottom(scroller)) return;
    const height = scroller.clientHeight;
    // Reads first (layout, then the current look of rows already moving), writes after.
    const planned = measureShifts(done, scroller).filter(function (entry) {
      if (Math.abs(entry.shift) < MIN_GLIDE_PX || Math.abs(entry.shift) > height) return false;   // still, or a jump
      const top = layoutTop(entry.row, scroller);
      const bottom = top + entry.row.offsetHeight;
      const offscreenAtStart = bottom + entry.shift < 0 || top + entry.shift > height;
      const offscreenAtEnd = bottom < 0 || top > height;
      return !(offscreenAtStart && offscreenAtEnd);
    }).map(function (entry) {
      let current = { transform: 'none', opacity: '1' };
      if (motions.has(entry.row)) {
        const style = window.getComputedStyle(entry.row);
        current = { transform: style.transform, opacity: style.opacity };
      }
      return { row: entry.row, shift: entry.shift, current: current };
    });
    planned.forEach(function (entry) {
      const from = 'translateY(' + entry.shift + 'px)' + (entry.current.transform && entry.current.transform !== 'none' ? ' ' + entry.current.transform : '');
      setMotion(entry.row, [{ opacity: entry.current.opacity, transform: from }, { opacity: 1, transform: 'none' }]);
    });
  }

  document.addEventListener('visibilitychange', function () {
    if (document.hidden) settleEverything();
  });
  if (reducedMotionQuery && reducedMotionQuery.addEventListener) {
    reducedMotionQuery.addEventListener('change', function () { if (reducedMotionQuery.matches) settleEverything(); });
  }

  window.MineruChatAppear = { prepare: prepare, rise: rise };
})();
