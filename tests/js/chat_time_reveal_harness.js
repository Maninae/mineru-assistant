// Drives app/static/js/chat_time_reveal.js through touch scenarios on stub elements with a fake clock.
// Usage: node chat_time_reveal_harness.js <static/js dir>; prints one JSON object of results.
'use strict';
const fs = require('fs');
const path = require('path');

const jsDir = process.argv[2];
const WIDTH = 402;

let now = 1000;
let frames = [];
let timers = [];
function flushFrames() {
  for (let guard = 0; guard < 20 && frames.length; guard += 1) {
    const queued = frames; frames = [];
    queued.forEach(function (fn) { fn(now); });
  }
}
function runTimers() {
  const due = timers; timers = [];
  due.forEach(function (t) { if (t.live) t.fn(); });
}

function element(name, extra) {
  const listeners = {};
  const classes = new Set();
  return Object.assign({
    name, style: {}, nodeType: 1, parentElement: null, scrollWidth: 100, clientWidth: 100, scrollLeft: 0,
    classList: {
      add: function () { [].forEach.call(arguments, function (c) { classes.add(c); }); },
      remove: function () { [].forEach.call(arguments, function (c) { classes.delete(c); }); },
      contains: function (c) { return classes.has(c); },
    },
    classes: classes,
    closest: function () { return null; },
    addEventListener: function (type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener: function (type, fn) { listeners[type] = (listeners[type] || []).filter(function (f) { return f !== fn; }); },
    fire: function (type, event) { (listeners[type] || []).slice().forEach(function (fn) { fn(event); }); },
  }, extra || {});
}

let touchScreen = true;
let standalone = false;
let menuOpen = false;
let selectionCollapsed = true;
const docListeners = {};
global.document = {
  hidden: false,
  querySelector: function (sel) { return sel === '.chat-action-menu' && menuOpen ? {} : null; },
  addEventListener: function (type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
};
global.window = global;
Object.assign(global, {
  innerWidth: WIDTH,
  matchMedia: function (q) {
    if (q.indexOf('pointer: coarse') >= 0) return { matches: touchScreen };
    if (q.indexOf('standalone') >= 0) return { matches: standalone };
    return { matches: false };
  },
  getSelection: function () { return { isCollapsed: selectionCollapsed }; },
  getComputedStyle: function (el) { return { overflowX: el.overflowX || 'visible' }; },
  requestAnimationFrame: function (fn) { frames.push(fn); return frames.length; },
  cancelAnimationFrame: function () {},
  setTimeout: function (fn) { const t = { fn, live: true }; timers.push(t); return t; },
  clearTimeout: function (t) { if (t) t.live = false; },
});
Object.defineProperty(global, 'navigator', { value: { get standalone() { return standalone; } }, configurable: true });
Date.now = function () { return now; };

eval(fs.readFileSync(path.join(jsDir, 'chat_time_reveal.js'), 'utf8'));

function setup() {
  const scroller = element('scroller');
  const thread = element('thread', { parentElement: scroller });
  const log = element('log', { parentElement: thread });
  const pending = element('pending', { parentElement: thread });
  const target = element('bubble', { parentElement: log });
  const api = window.MineruChatTimeReveal.attach({ scroller, thread, layers: [log, pending] });
  return { scroller, thread, log, pending, target, api };
}

function point(x, y) { return { clientX: x, clientY: y }; }

// A drag along `path` ([[x, y], ...]); returns what the module did. Each move is 16 ms apart.
function drag(world, path, options) {
  const opts = options || {};
  const prevented = [];
  world.scroller.fire('touchstart', { touches: [point(path[0][0], path[0][1])], target: opts.target || world.target });
  now += opts.restMs || 0;
  let maxOffset = 0;
  path.slice(1).forEach(function (p) {
    now += 16;
    let wasPrevented = false;
    world.scroller.fire('touchmove', { touches: opts.twoFingers ? [point(p[0], p[1]), point(0, 0)] : [point(p[0], p[1])],
      cancelable: !opts.uncancelable, preventDefault: function () { wasPrevented = true; } });
    prevented.push(wasPrevented);
    flushFrames();
    const offset = parseFloat(String(world.log.style.translate || '0'));
    maxOffset = Math.min(maxOffset, offset);
  });
  const midRevealing = world.thread.classList.contains('chat-revealing');
  const midTranslate = world.log.style.translate || '';
  const midPendingTranslate = world.pending.style.translate || '';
  let endPrevented = false;
  world.scroller.fire('touchend', { touches: [], preventDefault: function () { endPrevented = true; } });
  const settling = world.thread.classList.contains('chat-reveal-settling');
  flushFrames();
  const releasedTo = world.log.style.translate || '';
  world.log.fire('transitionend', { target: world.log, propertyName: 'translate' });
  return {
    anyMovePrevented: prevented.some(Boolean), firstMovePrevented: prevented[0] || false,
    maxOffset: Math.round(maxOffset * 10) / 10, midRevealing, midTranslate, midPendingTranslate, endPrevented,
    settling, releasedTo,
    afterSettle: { revealing: world.thread.classList.contains('chat-revealing'),
      settling: world.thread.classList.contains('chat-reveal-settling'), translate: world.log.style.translate || '',
      pendingTranslate: world.pending.style.translate || '' },
  };
}

function leftPath(fromX, distance, dyPerStep) {
  const steps = [];
  for (let i = 0; i <= 12; i += 1) steps.push([fromX - (distance * i) / 12, 400 + (dyPerStep || 0) * i]);
  return steps;
}

const results = {};
const R = window.MineruChatTimeReveal;
results.rubber = {
  max: R.REVEAL_MAX_PX,
  at10: R.rubberBand(10), at38: R.rubberBand(38), at64: R.rubberBand(64), at200: R.rubberBand(200), at1000: R.rubberBand(1000),
  monotonic: [0, 10, 30, 38.4, 39, 50, 80, 120, 300].every(function (v, i, a) { return i === 0 || R.rubberBand(v) >= R.rubberBand(a[i - 1]); }),
};

results.left_drag = drag(setup(), leftPath(300, 150));
results.uncancelable = drag(setup(), leftPath(300, 150), { uncancelable: true });
results.vertical_drag = drag(setup(), [[300, 400], [298, 430], [296, 470], [290, 520]]);
results.right_drag = drag(setup(), [[100, 400], [130, 401], [180, 402], [240, 403]]);
results.diagonal_drag = drag(setup(), leftPath(300, 60, 4));   // 5 px left, 4 px down per step: too steep
results.left_edge_start = drag(setup(), leftPath(20, 100));
results.right_edge_tab = drag(setup(), leftPath(WIDTH - 10, 100));
standalone = true;
results.right_edge_app = drag(setup(), leftPath(WIDTH - 10, 100));
standalone = false;
results.rested_press = drag(setup(), leftPath(300, 120), { restMs: 400 });
menuOpen = true;
results.menu_open = drag(setup(), leftPath(300, 120));
menuOpen = false;
selectionCollapsed = false;
results.selection_active = drag(setup(), leftPath(300, 120));
selectionCollapsed = true;
results.two_fingers = drag(setup(), leftPath(300, 120), { twoFingers: true });
touchScreen = false;
results.desktop = drag(setup(), leftPath(300, 120));
touchScreen = true;

// A wide code block not yet at its right end scrolls first; at its end the reveal starts.
(function () {
  const world = setup();
  const pre = element('pre', { parentElement: world.log, scrollWidth: 600, clientWidth: 300, scrollLeft: 0, overflowX: 'auto' });
  const code = element('code', { parentElement: pre });
  results.wide_code_not_at_end = drag(world, leftPath(300, 120), { target: code });
  pre.scrollLeft = 300;
  results.wide_code_at_end = drag(world, leftPath(300, 120), { target: code });
})();

// Skipped targets (fields, menus, viewer, select-text bubble).
(function () {
  const world = setup();
  const field = element('textarea', { closest: function (sel) { return sel.indexOf('textarea') >= 0 ? this : null; } });
  results.field_start = drag(world, leftPath(300, 120), { target: field });
})();

// The page hides mid-reveal: everything resets.
(function () {
  const world = setup();
  world.scroller.fire('touchstart', { touches: [point(300, 400)], target: world.target });
  [280, 260, 240].forEach(function (x) { now += 16; world.scroller.fire('touchmove', { touches: [point(x, 400)], cancelable: true, preventDefault() {} }); flushFrames(); });
  const before = world.thread.classList.contains('chat-revealing');
  document.hidden = true;
  (docListeners.visibilitychange || []).forEach(function (fn) { fn(); });
  document.hidden = false;
  results.hidden_resets = { before, after: world.thread.classList.contains('chat-revealing'), translate: world.log.style.translate };
})();

// No transitionend (a reduced-motion or interrupted transition): the fallback timer still settles.
(function () {
  const world = setup();
  world.scroller.fire('touchstart', { touches: [point(300, 400)], target: world.target });
  [280, 250, 200].forEach(function (x) { now += 16; world.scroller.fire('touchmove', { touches: [point(x, 400)], cancelable: true, preventDefault() {} }); flushFrames(); });
  world.scroller.fire('touchend', { touches: [], preventDefault() {} });
  flushFrames();
  runTimers();
  results.fallback_settles = { revealing: world.thread.classList.contains('chat-revealing'), translate: world.log.style.translate };
})();

// A new drag starts during the spring-back, before its release frame ran: that stale frame must not
// snap the new drag's offset back to 0.
(function () {
  const world = setup();
  world.scroller.fire('touchstart', { touches: [point(300, 400)], target: world.target });
  [280, 250, 200].forEach(function (x) { now += 16; world.scroller.fire('touchmove', { touches: [point(x, 400)], cancelable: true, preventDefault() {} }); flushFrames(); });
  world.scroller.fire('touchend', { touches: [], preventDefault() {} });   // release frame queued, not run
  world.scroller.fire('touchstart', { touches: [point(300, 400)], target: world.target });
  [285, 270, 240].forEach(function (x) { now += 16; world.scroller.fire('touchmove', { touches: [point(x, 400)], cancelable: true, preventDefault() {} }); });
  flushFrames();
  results.redrag_during_spring = { translate: world.log.style.translate, revealing: world.thread.classList.contains('chat-revealing') };
})();

process.stdout.write(JSON.stringify(results));
