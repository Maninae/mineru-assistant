/*
 * Interactive horizontal swipe between two stacked phone panes, like iOS's own
 * back gesture: the front pane follows the finger 1:1, the pane underneath
 * shows through with a slight parallax and a dim that lifts as it is revealed,
 * and on release the move either completes or springs back.
 *
 * Callers (chat_outer_pane.js, shell_edge_back.js) keep their own rules for
 * WHEN a touch may start a swipe and WHAT completing it does; this module owns
 * only the drag, the paint and the settle animation.
 *
 *   track(target, {
 *     direction:   +1 right swipe uncovers the back pane (front slides out to the right)
 *                  -1 left swipe brings the front pane in from the right edge
 *     claimStart:  preventDefault the starting touch (keeps iOS's history Back out)
 *     shouldStart(touch, event) -> bool
 *     lockDistancePx, maxSlope (optional): movement before choosing an axis, and the largest
 *                  |dy| / |dx| that still reads as sideways (defaults 8 px, 0.6)
 *     maxHoldMs (optional): a touch that rests this long before moving is a press, never a swipe
 *     allowLock() (optional) -> bool, asked once the touch reads as sideways, before prepare()
 *     prepare()    -> scene or null, called once the swipe is known to be sideways:
 *                     { front, back: [elements], dimZIndex, restore() }
 *                     prepare makes both panes visible; restore() undoes exactly that.
 *     complete(done) navigate, then call done() once the new view is on screen, or
 *                  done(false) if it did not happen (the front pane then slides back).
 *     completeInstant() the reduced-motion path: navigate with no drag paint at all.
 *   })
 *
 * - Paint is the CSS `translate` property and opacity only (composited), written
 *   once per animation frame. `translate` composes with `transform`, which
 *   chat_viewport.js owns on the chat view while the keyboard is up.
 * - Position is `cover`: 1 = front pane fully on screen, 0 = front pane off the
 *   right edge. A right swipe drives it 1 -> 0, a left swipe 0 -> 1.
 * - A focused field is blurred as the swipe starts, so the keyboard closes first.
 * - A second finger, touchcancel, a hidden page or a rotation cancels the drag (it springs back).
 * - prefers-reduced-motion: no drag paint; past the distance the panes switch at once.
 * - An unclaimed start (a swipe from mid-screen) keeps its touchstart passive, so taps, long
 *   presses and scrolls behave normally; after such a drag the click that follows is swallowed,
 *   so a link or row under the finger does not open too.
 */
(function () {
  'use strict';

  const COMMIT_FRACTION = 0.35;          // released past this share of the width: complete
  const FLICK_VELOCITY_PX_PER_MS = 0.45; // released faster than this in the swipe direction: complete
  const FLICK_MIN_DISTANCE_PX = 20;      // ...as long as the finger travelled at least this far
  const DIRECTION_LOCK_PX = 8;           // movement before deciding sideways vs scroll
  const SWIPE_MAX_SLOPE = 0.6;           // |dy| / |dx| above this reads as a vertical scroll
  const INSTANT_MIN_DISTANCE_PX = 60;    // reduced-motion swipe: plain distance threshold
  const VELOCITY_WINDOW_MS = 100;        // release velocity is measured over the last stretch
  const RELEASE_REST_MS = 60;            // no move for this long before lifting: velocity 0
  const PARALLAX_FRACTION = 0.3;         // the back pane rests this share of the width to the left
  const DIM_MAX_OPACITY = 0.12;
  const SETTLE_MS_FULL_WIDTH = 380;      // a settle across the whole width takes this long
  const SETTLE_MS_MIN = 150;
  const SETTLE_EASING = 'cubic-bezier(0.22, 0.8, 0.28, 1)';
  const SETTLE_FALLBACK_SLACK_MS = 120;  // transitionend can be skipped (hidden tab); finish anyway
  const NAVIGATION_WAIT_MS = 700;        // complete() that never calls done() still cleans up
  const CLICK_SWALLOW_MS = 400;          // after an unclaimed drag, the next click is not a tap

  let dimLayer = null;
  let busy = false;                       // one swipe at a time, across every tracked target

  function prefersReducedMotion() {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  }

  function dim() {
    if (!dimLayer) {
      dimLayer = document.createElement('div');
      dimLayer.className = 'edge-swipe-dim';
      dimLayer.setAttribute('aria-hidden', 'true');
    }
    if (!dimLayer.isConnected) document.body.appendChild(dimLayer);
    return dimLayer;
  }

  function paint(scene, cover) {
    const width = scene.width;
    scene.front.style.translate = ((1 - cover) * width).toFixed(1) + 'px 0';
    const backX = (-cover * PARALLAX_FRACTION * width).toFixed(1) + 'px 0';
    scene.back.forEach(function (element) { element.style.translate = backX; });
    dimLayer.style.opacity = (cover * DIM_MAX_OPACITY).toFixed(3);
  }

  function setTransition(scene, value) {
    scene.front.style.transition = value;
    scene.back.forEach(function (element) { element.style.transition = value; });
    dimLayer.style.transition = value;
  }

  function beginScene(scene) {
    scene.width = window.innerWidth || document.documentElement.clientWidth;
    const layer = dim();
    layer.style.zIndex = String(scene.dimZIndex);
    layer.hidden = false;
    scene.front.classList.add('edge-swipe-front');
    scene.back.forEach(function (element) { element.classList.add('edge-swipe-back'); });
  }

  function endScene(scene) {
    [scene.front].concat(scene.back).forEach(function (element) {
      element.style.translate = '';
      element.style.transition = '';
      element.classList.remove('edge-swipe-front', 'edge-swipe-back');
    });
    dimLayer.style.transition = '';
    dimLayer.style.opacity = '0';
    dimLayer.hidden = true;
    scene.restore();
  }

  // Animate from `fromCover` to `toCover`, then call done once (transitionend on the front pane,
  // or the fallback timer when it is skipped, e.g. a hidden page).
  function settle(scene, fromCover, toCover, done) {
    let finished = false;
    function finish() {
      if (finished) return;
      finished = true;
      scene.front.removeEventListener('transitionend', onEnd);
      setTransition(scene, '');
      done();
    }
    function onEnd(event) { if (event.target === scene.front && event.propertyName === 'translate') finish(); }
    paint(scene, fromCover);
    if (fromCover === toCover) { finish(); return; }   // nothing to animate, so no transitionend would come
    const duration = Math.max(SETTLE_MS_MIN, Math.abs(toCover - fromCover) * SETTLE_MS_FULL_WIDTH);
    const transition = 'translate ' + duration + 'ms ' + SETTLE_EASING + ', opacity ' + duration + 'ms ' + SETTLE_EASING;
    // Flush the start position as computed style, so the transition runs from exactly there.
    void window.getComputedStyle(scene.front).translate;
    scene.front.addEventListener('transitionend', onEnd);
    window.setTimeout(finish, duration + SETTLE_FALLBACK_SLACK_MS);
    setTransition(scene, transition);
    paint(scene, toCover);
  }

  function blurFocusedField() {
    const active = document.activeElement;
    if (active && active !== document.body && typeof active.blur === 'function'
        && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName)) {
      active.blur();
    }
  }

  // Release velocity in px/ms along x over the last VELOCITY_WINDOW_MS of moves; 0 when the
  // finger rested before lifting (a hold, then release, is never a flick).
  function releaseVelocity(samples, releaseTime) {
    if (samples.length < 2) return 0;
    const last = samples[samples.length - 1];
    if (releaseTime - last.t > RELEASE_REST_MS) return 0;
    let first = samples[0];
    for (let i = samples.length - 1; i >= 0; i -= 1) {
      if (last.t - samples[i].t > VELOCITY_WINDOW_MS) break;
      first = samples[i];
    }
    const dt = last.t - first.t;
    return dt > 0 ? (last.x - first.x) / dt : 0;
  }

  function shouldComplete(direction, dx, width, velocity) {
    const travel = dx * direction;              // distance moved in the swipe's direction
    const along = velocity * direction;
    if (along <= -FLICK_VELOCITY_PX_PER_MS) return false;   // flicked back: cancel
    if (along >= FLICK_VELOCITY_PX_PER_MS && travel >= FLICK_MIN_DISTANCE_PX) return true;
    return travel >= width * COMMIT_FRACTION;
  }

  // The one drag in progress anywhere (cancel function), so page-level events can end it.
  let cancelActiveDrag = null;
  let activeDragWidth = 0;
  function cancelDragOnPageChange() { if (cancelActiveDrag) cancelActiveDrag(); }
  document.addEventListener('visibilitychange', function () { if (document.hidden) cancelDragOnPageChange(); });
  window.addEventListener('pagehide', cancelDragOnPageChange);
  // Rotation changes the width; the keyboard closing (the swipe blurs the field) only changes height.
  window.addEventListener('resize', function () {
    if (cancelActiveDrag && window.innerWidth !== activeDragWidth) cancelDragOnPageChange();
  });

  // One capture-phase click blocker after an unclaimed drag (its touchstart was never cancelled).
  // Only the finger's own click: complete() may click a back button itself, and that must land.
  // iOS usually sends no click after a moved finger, so the next touchstart disarms it: the
  // dragged finger's click always comes before any new touch, and a fresh tap must work.
  function swallowNextClick() {
    function disarm() {
      document.removeEventListener('click', block, true);
      document.removeEventListener('touchstart', disarm, true);
    }
    function block(event) {
      if (!event.isTrusted) return;
      event.preventDefault();
      event.stopPropagation();
      disarm();
    }
    document.addEventListener('click', block, true);
    document.addEventListener('touchstart', disarm, { capture: true, passive: true });
    window.setTimeout(disarm, CLICK_SWALLOW_MS);
  }

  function findTouch(list, identifier) {
    for (let i = 0; i < list.length; i += 1) if (list[i].identifier === identifier) return list[i];
    return null;
  }

  function track(target, config) {
    const direction = config.direction;
    const startCover = direction > 0 ? 1 : 0;
    const lockDistance = config.lockDistancePx || DIRECTION_LOCK_PX;
    const maxSlope = config.maxSlope || SWIPE_MAX_SLOPE;
    const maxHoldMs = config.maxHoldMs || 0;
    // { id, x, y, phase: 'pending' | 'drag' | 'instant', scene, samples, dx, frame, releaseTime }
    let gesture = null;

    function coverFor(dx, width) {
      const progress = Math.min(1, Math.max(0, (dx * direction) / width));
      return direction > 0 ? 1 - progress : progress;
    }

    function schedulePaint() {
      if (gesture.frame) return;
      const current = gesture;
      current.frame = window.requestAnimationFrame(function () {
        current.frame = 0;
        if (gesture !== current || current.phase !== 'drag') return;
        paint(current.scene, coverFor(current.dx, current.scene.width));
      });
    }

    function lockDirection(dx, dy, event) {
      if (Math.abs(dy) > Math.abs(dx) * maxSlope || dx * direction <= 0) {
        gesture = null;   // a scroll, or the other way: not this swipe
        return;
      }
      // An unclaimed move that is no longer cancelable means iOS is already scrolling: let it.
      const scrolling = !config.claimStart && !event.cancelable;
      const held = scrolling || (maxHoldMs && event.timeStamp - gesture.startTime > maxHoldMs);
      if (held || (config.allowLock && !config.allowLock())) {
        gesture = null;   // a long press (menu, selection) that then moved, or the caller said no
        return;
      }
      if (prefersReducedMotion()) {
        gesture.phase = 'instant';
        return;
      }
      const scene = config.prepare();
      if (!scene) { gesture = null; return; }
      busy = true;
      blurFocusedField();
      beginScene(scene);
      gesture.scene = scene;
      gesture.phase = 'drag';
      activeDragWidth = scene.width;
      cancelActiveDrag = function () { if (gesture && gesture.phase === 'drag') release(null, true); };
      paint(scene, startCover);
      if (!config.claimStart && event.cancelable) event.preventDefault();
    }

    function finishScene(scene) {
      endScene(scene);
      busy = false;
    }

    function release(touch, cancelled) {
      const current = gesture;
      gesture = null;
      if (current.frame) window.cancelAnimationFrame(current.frame);
      if (current.phase === 'instant') {
        const dx = touch ? touch.clientX - current.x : 0;
        const dy = touch ? touch.clientY - current.y : 0;
        if (!cancelled && dx * direction >= INSTANT_MIN_DISTANCE_PX && Math.abs(dy) <= Math.abs(dx) * maxSlope) {
          if (!config.claimStart) swallowNextClick();
          config.completeInstant();
        }
        return;
      }
      if (current.phase !== 'drag') return;
      cancelActiveDrag = null;
      if (!config.claimStart) swallowNextClick();
      const scene = current.scene;
      const fromCover = coverFor(current.dx, scene.width);
      const velocity = cancelled ? 0 : releaseVelocity(current.samples, current.releaseTime);
      if (cancelled || !shouldComplete(direction, current.dx, scene.width, velocity)) {
        settle(scene, fromCover, startCover, function () { finishScene(scene); });
        return;
      }
      const endCover = 1 - startCover;
      settle(scene, fromCover, endCover, function () {
        let answered = false;
        // landed false: the navigation did not happen, so the front pane slides back into place.
        function done(landed) {
          if (answered) return;
          answered = true;
          if (landed === false) settle(scene, endCover, startCover, function () { finishScene(scene); });
          else finishScene(scene);
        }
        window.setTimeout(done, NAVIGATION_WAIT_MS);
        config.complete(done);
      });
    }

    target.addEventListener('touchstart', function (event) {
      if (gesture) {
        // Another finger landed (or the last touch's end never arrived): a drag springs back.
        if (gesture.phase === 'drag') release(null, true);
        gesture = null;
      }
      if (event.touches.length !== 1) return;
      const touch = event.touches[0];
      if (busy) {
        // A drag on another target whose end never arrived springs back too.
        if (cancelActiveDrag) cancelActiveDrag();
        // Mid-settle: still claim edge starts, so standalone iOS cannot run its own Back now.
        if (config.claimStart && config.shouldStart(touch, event)) event.preventDefault();
        return;
      }
      if (!config.shouldStart(touch, event)) return;
      gesture = { id: touch.identifier, x: touch.clientX, y: touch.clientY, phase: 'pending', scene: null,
        startTime: event.timeStamp,
        samples: [{ x: touch.clientX, t: event.timeStamp }], dx: 0, frame: 0, releaseTime: 0 };
      if (config.claimStart) event.preventDefault();
    }, { passive: !config.claimStart });

    // A claimed start already keeps the page from scrolling, so its moves stay passive (scrolling
    // never waits on this listener). An unclaimed start (the folder pane) cancels moves once it is
    // sideways, so that one target's touchmove is non-passive; it returns at once with no gesture.
    const cancelMoves = !config.claimStart;
    target.addEventListener('touchmove', function (event) {
      if (!gesture) return;
      const touch = findTouch(event.touches, gesture.id);
      if (!touch) return;
      const dx = touch.clientX - gesture.x;
      const dy = touch.clientY - gesture.y;
      gesture.dx = dx;
      gesture.samples.push({ x: touch.clientX, t: event.timeStamp });
      if (gesture.samples.length > 12) gesture.samples.shift();
      if (gesture.phase === 'pending') {
        if (Math.max(Math.abs(dx), Math.abs(dy)) < lockDistance) return;
        lockDirection(dx, dy, event);
        return;
      }
      if (gesture.phase === 'drag') {
        if (cancelMoves && event.cancelable) event.preventDefault();
        schedulePaint();
      }
    }, { passive: !cancelMoves });

    target.addEventListener('touchend', function (event) {
      if (!gesture) return;
      const touch = findTouch(event.changedTouches, gesture.id);
      if (!touch) return;   // a different finger lifted
      gesture.dx = touch.clientX - gesture.x;
      gesture.releaseTime = event.timeStamp;
      if (gesture.phase === 'pending') { gesture = null; return; }   // too short to pick a direction
      release(touch, false);
    }, { passive: true });

    target.addEventListener('touchcancel', function (event) {
      if (!gesture || !findTouch(event.changedTouches, gesture.id)) return;
      if (gesture.phase === 'pending') { gesture = null; return; }
      release(null, true);
    }, { passive: true });
  }

  window.MineruEdgeSwipeDrag = { track };
})();
