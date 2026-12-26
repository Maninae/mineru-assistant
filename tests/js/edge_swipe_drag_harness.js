// Drives app/static/js/edge_swipe_drag.js through one touch scenario on a stub DOM with a fake clock.
// Usage: node edge_swipe_drag_harness.js <static/js dir> <scenario>; prints one JSON line.
'use strict';
const fs = require('fs');
const path = require('path');

const [, , jsDir, scenario] = process.argv;
const WIDTH = 400;

// ---- fake clock: timers and animation frames run only when flushed ------------------------------
let now = 0;
let timers = [];
let frames = [];
function flush() {
  for (let guard = 0; guard < 200 && (timers.length || frames.length); guard += 1) {
    const queuedFrames = frames; frames = [];
    queuedFrames.forEach(function (f) { if (f.live) f.fn(now); });
    timers.sort(function (a, b) { return a.at - b.at; });
    const timer = timers.shift();
    if (timer) { now = Math.max(now, timer.at); timer.fn(); }
  }
}

function element(name) {
  const listeners = {};
  const classes = new Set();
  return {
    name, style: {}, hidden: false, isConnected: true, tagName: 'DIV',
    classList: { add: function () { [].forEach.call(arguments, function (c) { classes.add(c); }); },
      remove: function () { [].forEach.call(arguments, function (c) { classes.delete(c); }); },
      contains: function (c) { return classes.has(c); } },
    setAttribute: function () {},
    addEventListener: function (type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener: function (type, fn) { listeners[type] = (listeners[type] || []).filter(function (f) { return f !== fn; }); },
    fire: function (type, event) { (listeners[type] || []).slice().forEach(function (fn) { fn(event); }); },
  };
}

let reducedMotion = scenario === 'reduced_motion';
const documentElement = element('document');
global.document = Object.assign(documentElement, {
  hidden: false, activeElement: null, documentElement: { clientWidth: WIDTH },
  body: { appendChild: function () {} }, createElement: function () { return element('dim'); },
});
const windowElement = element('window');
global.window = Object.assign(windowElement, {
  innerWidth: WIDTH,
  matchMedia: function (query) { return { matches: query.indexOf('reduced-motion') >= 0 && reducedMotion }; },
  requestAnimationFrame: function (fn) { const f = { fn, live: true }; frames.push(f); return frames.length; },
  cancelAnimationFrame: function () {},
  setTimeout: function (fn, ms) { timers.push({ fn, at: now + (ms || 0) }); return timers.length; },
  getComputedStyle: function (el) { return { translate: el.style.translate || 'none' }; },
});

eval(fs.readFileSync(path.join(jsDir, 'edge_swipe_drag.js'), 'utf8'));

// ---- one tracked target, recording what the engine asked of its caller ---------------------------
const target = element('target');
const front = element('front');
const back = element('back');
const calls = { prepare: 0, restore: 0, complete: 0, completeInstant: 0 };
const landed = scenario === 'not_landed' ? false : true;
// anywhere_* scenarios: the mid-screen caller's settings (unclaimed start, 12 px / 1.5x lock, 350 ms hold).
const anywhere = scenario.indexOf('anywhere_') === 0;
const lockAllowed = scenario !== 'anywhere_lock_refused';
window.MineruEdgeSwipeDrag.track(target, Object.assign({
  direction: 1,
  claimStart: !anywhere,
  shouldStart: function (touch) { return anywhere ? touch.clientX > 24 : touch.clientX <= 24; },
  prepare: function () {
    calls.prepare += 1;
    return { front, back: [back], dimZIndex: 2, restore: function () { calls.restore += 1; } };
  },
  complete: function (done) { calls.complete += 1; done(landed); },
  completeInstant: function () { calls.completeInstant += 1; },
}, anywhere ? { lockDistancePx: 12, maxSlope: 1 / 1.5, maxHoldMs: 350, allowLock: function () { return lockAllowed; } } : {}));

let startPrevented = null;
let movesPrevented = 0;
function touch(id, x, y) { return { identifier: id, clientX: x, clientY: y === undefined ? 300 : y }; }
function event(touches, changed) {
  return { touches, changedTouches: changed || touches, timeStamp: now, cancelable: true, defaultPrevented: false,
    preventDefault: function () { this.defaultPrevented = true; } };
}
function start(id, x, others) {
  const e = event((others || []).concat([touch(id, x)])); target.fire('touchstart', e); startPrevented = e.defaultPrevented;
}
function move(id, x, others, y) {
  now += 16; const e = event((others || []).concat([touch(id, x, y)])); target.fire('touchmove', e);
  if (e.defaultPrevented) movesPrevented += 1;
}
// A click reaching the document after the gesture: was it swallowed?
function clickAfter(trusted) {
  const e = { isTrusted: trusted !== false, defaultPrevented: false, stopped: false, preventDefault: function () { this.defaultPrevented = true; },
    stopPropagation: function () { this.stopped = true; } };
  document.fire('click', e); return e.defaultPrevented;
}
function end(id, x, restMs, remaining) {
  now += restMs || 0;
  target.fire('touchend', event(remaining || [], [touch(id, x)]));
}
// A slow drag from the edge to x in 16 ms steps of 10 px.
function drag(id, toX) { start(id, 4); for (let x = 14; x <= toX; x += 10) move(id, x); }

const result = { scenario };
let midTranslate = null;
if (scenario === 'complete' || scenario === 'not_landed') {
  drag(1, 204); flush(); midTranslate = front.style.translate; end(1, 204, 200);
} else if (scenario === 'spring_back') {
  drag(1, 84); flush(); midTranslate = front.style.translate; end(1, 84, 200);
} else if (scenario === 'flick') {
  start(1, 4); [12, 24, 40, 60].forEach(function (x) { now += 4; target.fire('touchmove', event([touch(1, x)])); });
  end(1, 60, 2);
} else if (scenario === 'second_finger') {
  drag(1, 104); start(2, 200, [touch(1, 104)]); end(1, 104, 0, [touch(2, 200)]); end(2, 200);
  flush(); result.restoreAfterFirst = calls.restore;
  drag(3, 204); end(3, 204, 200);   // the next swipe must still work
} else if (scenario === 'other_finger_lifts') {
  drag(1, 104); end(9, 300); result.completeAfterOtherLift = calls.complete; end(1, 204, 200);
} else if (scenario === 'page_hidden') {
  drag(1, 204); document.hidden = true; document.fire('visibilitychange', {}); end(1, 204, 200);
} else if (scenario === 'reduced_motion') {
  drag(1, 104); end(1, 104, 200);
} else if (scenario === 'anywhere_complete') {
  start(1, 150); for (let x = 160; x <= 330; x += 10) move(1, x); end(1, 330, 200);
  result.scriptClickSwallowed = clickAfter(false);   // complete() clicking a back button must land
  result.clickSwallowed = clickAfter();   // the browser's click lands right after touchend
  result.secondClickSwallowed = clickAfter();   // one click only
} else if (scenario === 'anywhere_vertical_then_sideways') {
  start(1, 150); move(1, 150, null, 315); move(1, 260, null, 320); move(1, 330, null, 320); end(1, 330, 200);
} else if (scenario === 'anywhere_slope_inside') {
  start(1, 150); move(1, 165, null, 309); for (let x = 175; x <= 330; x += 10) move(1, x, null, 309); end(1, 330, 200);
} else if (scenario === 'anywhere_slope_outside') {
  start(1, 150); move(1, 165, null, 311); for (let x = 175; x <= 330; x += 10) move(1, x, null, 311); end(1, 330, 200);
} else if (scenario === 'anywhere_below_lock_distance') {
  start(1, 150); move(1, 160); end(1, 160, 0); result.clickSwallowed = clickAfter();   // a tap stays a tap
} else if (scenario === 'anywhere_held_then_moved') {
  start(1, 150); now += 400; for (let x = 160; x <= 330; x += 10) move(1, x); end(1, 330, 200);
} else if (scenario === 'anywhere_tap_after_drag') {
  // iOS sent no click for the moved finger; the next tap's click must land.
  start(1, 150); for (let x = 160; x <= 230; x += 10) move(1, x); end(1, 230, 200);
  document.fire('touchstart', { touches: [touch(2, 100)] });
  result.clickSwallowed = clickAfter();
} else if (scenario === 'anywhere_already_scrolling') {
  start(1, 150);
  now += 16; const e = event([touch(1, 170)]); e.cancelable = false; target.fire('touchmove', e);
  for (let x = 180; x <= 330; x += 10) move(1, x); end(1, 330, 200);
} else if (scenario === 'anywhere_lock_refused') {
  start(1, 150); for (let x = 160; x <= 330; x += 10) move(1, x); end(1, 330, 200);
}
flush();

Object.assign(result, calls, {
  midTranslate,
  finalFrontTranslate: front.style.translate || '',
  finalBackTranslate: back.style.translate || '',
  finalTransition: front.style.transition || '',
  frontClassLeft: front.classList.contains('edge-swipe-front'),
  startPrevented, movesPrevented,
});
console.log(JSON.stringify(result));
