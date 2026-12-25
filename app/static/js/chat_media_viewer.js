/*
 * Full-screen photo viewer for chat attachments: open(sources, startIndex).
 *
 * Gestures (pointer events, so mouse, pen and touch share one path):
 *   - two pointers: pinch-zoom around their midpoint (1x..MAX_SCALE)
 *   - one pointer, zoomed in: pan (clamped so the photo cannot leave the screen)
 *   - one pointer at 1x: horizontal swipe = previous / next photo of the same
 *     message, downward swipe = close (the backdrop fades as it follows)
 *   - double tap / double click: toggle 1x and DOUBLE_TAP_SCALE at that point
 *   - single tap on the photo or backdrop, the x, Escape: close
 * History (app/CLAUDE.md, Back-button model): opening pushes one entry that
 * carries `chatMediaViewer: true` on top of the current state; the browser/OS
 * Back pops it and closes the viewer; closing from the UI calls history.back().
 * The router sees the popped-to state (the chat view it was already on) and
 * re-applies it, which is a no-op for an active chat.
 */
(function () {
  'use strict';

  const MAX_SCALE = 5;
  const DOUBLE_TAP_SCALE = 2.5;
  const TAP_MAX_MOVE_PX = 10;
  const TAP_MAX_MS = 300;
  const DOUBLE_TAP_MS = 300;
  const SWIPE_NEXT_PX = 60;
  const SWIPE_CLOSE_PX = 90;
  const HISTORY_FLAG = 'chatMediaViewer';

  const view = {
    root: null, stage: null, img: null, counter: null, prev: null, next: null, missing: null,
    sources: [], index: 0, open: false, pushedHistory: false, returnFocus: null,
    scale: 1, tx: 0, ty: 0, swipeX: 0, swipeY: 0,
    pointers: new Map(), gesture: null, lastTap: null, tapTimer: null,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function build() {
    const root = el('div', 'chat-viewer');
    root.setAttribute('role', 'dialog');
    root.setAttribute('aria-modal', 'true');
    root.setAttribute('aria-label', 'Photo');
    root.hidden = true;
    const stage = el('div', 'chat-viewer-stage');
    const img = el('img', 'chat-viewer-img');
    img.alt = '';
    img.draggable = false;
    const missing = el('div', 'chat-viewer-missing', 'This photo has expired.');
    missing.hidden = true;
    stage.appendChild(img);
    stage.appendChild(missing);
    root.appendChild(stage);
    const close = el('button', 'chat-viewer-close');
    close.type = 'button';
    close.setAttribute('aria-label', 'Close');
    close.appendChild(el('span', null, '\u00d7'));
    close.addEventListener('click', requestClose);
    const counter = el('div', 'chat-viewer-counter');
    const prev = el('button', 'chat-viewer-nav prev', '\u2039');
    prev.type = 'button';
    prev.setAttribute('aria-label', 'Previous photo');
    prev.addEventListener('click', function () { show(view.index - 1); });
    const next = el('button', 'chat-viewer-nav next', '\u203a');
    next.type = 'button';
    next.setAttribute('aria-label', 'Next photo');
    next.addEventListener('click', function () { show(view.index + 1); });
    [close, counter, prev, next].forEach(function (node) { root.appendChild(node); });
    img.addEventListener('error', function () { img.hidden = true; missing.hidden = false; });
    img.addEventListener('load', function () { img.hidden = false; missing.hidden = true; });
    stage.addEventListener('pointerdown', onPointerDown);
    stage.addEventListener('pointermove', onPointerMove);
    stage.addEventListener('pointerup', onPointerUp);
    stage.addEventListener('pointercancel', onPointerUp);
    stage.addEventListener('wheel', onWheel, { passive: false });
    document.body.appendChild(root);
    Object.assign(view, { root: root, stage: stage, img: img, counter: counter, prev: prev, next: next, missing: missing });
  }

  // ---- transform -----------------------------------------------------------

  function clampPan() {
    const width = view.img.offsetWidth * view.scale;
    const height = view.img.offsetHeight * view.scale;
    const maxX = Math.max(0, (width - view.stage.clientWidth) / 2);
    const maxY = Math.max(0, (height - view.stage.clientHeight) / 2);
    view.tx = Math.min(maxX, Math.max(-maxX, view.tx));
    view.ty = Math.min(maxY, Math.max(-maxY, view.ty));
  }

  function paint(animate) {
    view.img.classList.toggle('animate', !!animate);
    const x = view.tx + view.swipeX;
    const y = view.ty + view.swipeY;
    view.img.style.transform = 'translate(' + x + 'px,' + y + 'px) scale(' + view.scale + ')';
    const fade = view.scale === 1 ? Math.max(0.25, 1 - Math.max(0, view.swipeY) / 400) : 1;
    view.root.style.setProperty('--viewer-backdrop', String(fade));
    view.root.classList.toggle('zoomed', view.scale > 1);
  }

  function resetTransform(animate) {
    view.scale = 1;
    view.tx = 0;
    view.ty = 0;
    view.swipeX = 0;
    view.swipeY = 0;
    paint(animate);
  }

  // Zoom to `scale` keeping the stage point (px, py) still.
  function zoomAt(scale, px, py, animate) {
    const rect = view.stage.getBoundingClientRect();
    const cx = px - rect.left - rect.width / 2;
    const cy = py - rect.top - rect.height / 2;
    const next = Math.min(MAX_SCALE, Math.max(1, scale));
    const ratio = next / view.scale;
    view.tx = cx - (cx - view.tx) * ratio;
    view.ty = cy - (cy - view.ty) * ratio;
    view.scale = next;
    if (next === 1) { view.tx = 0; view.ty = 0; }
    clampPan();
    paint(animate);
  }

  // ---- gestures ------------------------------------------------------------

  function pointerList() { return Array.from(view.pointers.values()); }

  function startGesture() {
    const points = pointerList();
    if (points.length >= 2) {
      const a = points[0];
      const b = points[1];
      view.gesture = {
        type: 'pinch', startDistance: Math.hypot(a.x - b.x, a.y - b.y) || 1, startScale: view.scale,
        lastMid: { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 },
      };
    } else if (points.length === 1) {
      const p = points[0];
      view.gesture = { type: view.scale > 1 ? 'pan' : 'swipe', startX: p.x, startY: p.y, lastX: p.x, lastY: p.y,
        startTime: performance.now(), moved: false, axis: null };
    } else {
      view.gesture = null;
    }
  }

  function onPointerDown(event) {
    if (event.target.closest && event.target.closest('button')) return;
    // Throws NotFoundError when the pointer is no longer active (lifted mid-dispatch): track it anyway.
    try { view.stage.setPointerCapture(event.pointerId); } catch (_) { /* uncaptured is fine */ }
    view.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    startGesture();
  }

  function onPointerMove(event) {
    if (!view.pointers.has(event.pointerId)) return;
    view.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    const g = view.gesture;
    if (!g) return;
    if (g.type === 'pinch') {
      const points = pointerList();
      if (points.length < 2) return;
      const a = points[0];
      const b = points[1];
      const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      view.tx += mid.x - g.lastMid.x;   // the fingers' midpoint also pans
      view.ty += mid.y - g.lastMid.y;
      g.lastMid = mid;
      zoomAt(g.startScale * Math.hypot(a.x - b.x, a.y - b.y) / g.startDistance, mid.x, mid.y, false);
      return;
    }
    const dx = event.clientX - g.startX;
    const dy = event.clientY - g.startY;
    if (Math.abs(dx) > TAP_MAX_MOVE_PX || Math.abs(dy) > TAP_MAX_MOVE_PX) g.moved = true;
    if (g.type === 'pan') {
      view.tx += event.clientX - g.lastX;
      view.ty += event.clientY - g.lastY;
      g.lastX = event.clientX;
      g.lastY = event.clientY;
      clampPan();
      paint(false);
      return;
    }
    if (!g.moved) return;
    if (!g.axis) g.axis = Math.abs(dx) > Math.abs(dy) ? 'x' : 'y';
    view.swipeX = g.axis === 'x' ? dx : 0;
    view.swipeY = g.axis === 'y' ? Math.max(0, dy) : 0;
    paint(false);
  }

  function onPointerUp(event) {
    if (!view.pointers.has(event.pointerId)) return;
    view.pointers.delete(event.pointerId);
    const g = view.gesture;
    if (g && g.type === 'pinch') {
      if (view.pointers.size === 0 && view.scale < 1.05) resetTransform(true);
      startGesture();   // the finger still down continues as a pan
      if (view.gesture) view.gesture.moved = true;   // ending a pinch is never a tap
      return;
    }
    view.gesture = null;
    if (!g) return;
    if (!g.moved && performance.now() - g.startTime < TAP_MAX_MS && event.type === 'pointerup') {
      onTap(event.clientX, event.clientY);
      return;
    }
    if (g.type === 'swipe') {
      if (g.axis === 'x' && Math.abs(view.swipeX) > SWIPE_NEXT_PX && canStep(view.swipeX < 0 ? 1 : -1)) {
        show(view.index + (view.swipeX < 0 ? 1 : -1));
        return;
      }
      if (g.axis === 'y' && view.swipeY > SWIPE_CLOSE_PX) { requestClose(); return; }
      view.swipeX = 0;
      view.swipeY = 0;
      paint(true);
    }
  }

  function onTap(x, y) {
    const now = performance.now();
    const last = view.lastTap;
    if (last && now - last.time < DOUBLE_TAP_MS && Math.hypot(x - last.x, y - last.y) < 40) {
      window.clearTimeout(view.tapTimer);
      view.lastTap = null;
      if (view.scale > 1) resetTransform(true); else zoomAt(DOUBLE_TAP_SCALE, x, y, true);
      return;
    }
    view.lastTap = { time: now, x: x, y: y };
    window.clearTimeout(view.tapTimer);
    // A lone tap closes, once it is clear no second tap follows; a tap while zoomed only waits.
    view.tapTimer = window.setTimeout(function () {
      view.lastTap = null;
      if (view.scale === 1) requestClose();
    }, DOUBLE_TAP_MS);
  }

  function onWheel(event) {
    event.preventDefault();
    const factor = Math.exp(-event.deltaY * (event.ctrlKey ? 0.01 : 0.002));
    zoomAt(view.scale * factor, event.clientX, event.clientY, false);
  }

  function onKey(event) {
    if (!view.open) return;
    if (event.key === 'Escape') { event.preventDefault(); requestClose(); }
    else if (event.key === 'ArrowLeft') show(view.index - 1);
    else if (event.key === 'ArrowRight') show(view.index + 1);
  }

  // ---- open / show / close -------------------------------------------------

  function canStep(direction) {
    const target = view.index + direction;
    return target >= 0 && target < view.sources.length;
  }

  function show(index) {
    if (index < 0 || index >= view.sources.length) { view.swipeX = 0; paint(true); return; }
    view.index = index;
    view.img.hidden = false;
    view.missing.hidden = true;
    view.img.src = view.sources[index];
    resetTransform(false);
    const many = view.sources.length > 1;
    view.counter.hidden = !many;
    view.counter.textContent = (index + 1) + ' / ' + view.sources.length;
    view.prev.hidden = !many || index === 0;
    view.next.hidden = !many || index === view.sources.length - 1;
    // Warm the neighbours so a swipe lands on a decoded photo.
    [index - 1, index + 1].forEach(function (neighbour) {
      if (neighbour >= 0 && neighbour < view.sources.length) new Image().src = view.sources[neighbour];
    });
  }

  function open(sources, startIndex) {
    if (!Array.isArray(sources) || !sources.length) return;
    if (!view.root) build();
    view.sources = sources.slice();
    view.returnFocus = document.activeElement;
    // Never leave the keyboard up behind the viewer.
    if (view.returnFocus && /^(TEXTAREA|INPUT)$/.test(view.returnFocus.tagName)) view.returnFocus.blur();
    view.root.hidden = false;
    view.open = true;
    document.documentElement.classList.add('chat-viewer-open');
    show(Math.min(Math.max(0, startIndex || 0), sources.length - 1));
    view.root.querySelector('.chat-viewer-close').focus({ preventScroll: true });
    const state = Object.assign({}, history.state || {});
    state[HISTORY_FLAG] = true;
    history.pushState(state, '', window.location.href);
    view.pushedHistory = true;
  }

  function hide() {
    if (!view.open) return;
    view.open = false;
    view.pointers.clear();
    view.gesture = null;
    window.clearTimeout(view.tapTimer);
    view.root.hidden = true;
    view.img.removeAttribute('src');
    document.documentElement.classList.remove('chat-viewer-open');
    const back = view.returnFocus;
    view.returnFocus = null;
    if (back && back.focus && !/^(TEXTAREA|INPUT)$/.test(back.tagName) && document.contains(back)) {
      back.focus({ preventScroll: true });
    }
  }

  function requestClose() {
    if (!view.open) return;
    if (view.pushedHistory && history.state && history.state[HISTORY_FLAG]) {
      view.pushedHistory = false;
      history.back();   // popstate below hides it
      return;
    }
    view.pushedHistory = false;
    hide();
  }

  window.addEventListener('popstate', function (event) {
    if (!view.open) return;
    if (event.state && event.state[HISTORY_FLAG]) return;
    view.pushedHistory = false;
    hide();
  });
  document.addEventListener('keydown', onKey);

  window.MineruChatMediaViewer = { open, close: requestClose, isOpen: function () { return view.open; } };
})();
