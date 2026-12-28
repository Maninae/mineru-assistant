// Runs chat_appear.js under node against tiny stubs and prints one JSON result per scenario.
// Usage: node chat_appear_harness.js <static/js dir>
// Each scenario loads the script into a fresh context, so matchMedia / document.hidden are per scenario.
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(process.argv[2], 'chat_appear.js'), 'utf8');

function makeElement(name, top) {
  const element = {
    name: name, top: top || 0, isConnected: true, animations: [], lastElementChild: null,
    getBoundingClientRect() { return { top: this.top }; },
    animate(keyframes, options) {
      const record = { keyframes: keyframes, options: options, finished: false, cancelled: false };
      let resolveFinished;
      record.finished_promise = new Promise(function (resolve) { resolveFinished = resolve; });
      const animation = {
        finished: record.finished_promise,
        finish() { record.finished = true; resolveFinished(); },
        cancel() { record.cancelled = true; },
      };
      this.animations.push(record);
      return animation;
    },
  };
  return element;
}

function makeWorld(options) {
  const frames = [];
  const log = makeElement('chat-log');
  const pending = makeElement('chat-pending');
  const scroller = makeElement('chat-scroll');
  scroller.clientHeight = options.clientHeight || 700;
  const byId = { 'chat-log': log, 'chat-pending': pending, 'chat-scroll': scroller };
  const window = {
    innerHeight: 800,
    matchMedia() { return { matches: !!options.reducedMotion }; },
    requestAnimationFrame(callback) { frames.push(callback); return frames.length; },
    getComputedStyle() { return { transform: 'none' }; },
  };
  const document = { hidden: !!options.hidden, getElementById(id) { return byId[id] || null; } };
  function Element() {}
  Element.prototype.animate = function () {};
  const context = { window: window, document: document, Element: Element, DOMMatrixReadOnly: function () { this.m42 = 0; } };
  vm.createContext(context);
  vm.runInContext(source, context);
  return {
    api: window.MineruChatAppear, log: log, pending: pending,
    flushFrame() { const due = frames.splice(0); due.forEach(function (callback) { callback(); }); },
  };
}

function glideOf(element) {
  const record = element.animations[element.animations.length - 1];
  return record ? { from: record.keyframes[0].transform, to: record.keyframes[1].transform } : null;
}

const results = {};

// A live row rises once; re-appending the same node (the pending row's echo) does not rise it again.
(function () {
  const world = makeWorld({});
  const row = makeElement('row');
  world.api.prepare(); world.api.rise(row); world.api.rise(row); world.flushFrame();
  results.rise_once = { count: row.animations.length, keyframes: row.animations[0] && row.animations[0].keyframes,
    duration: row.animations[0] && row.animations[0].options.duration };
})();

// prefers-reduced-motion and a hidden page: no animation at all, but the row is still marked shown.
['reducedMotion', 'hidden'].forEach(function (flag) {
  const options = {}; options[flag] = true;
  const world = makeWorld(options);
  const row = makeElement('row');
  world.log.lastElementChild = makeElement('anchor', 500);
  world.api.prepare(); world.api.rise(row); world.flushFrame();
  results['no_motion_' + flag] = { rowAnimations: row.animations.length, glides: world.log.animations.length,
    marked: row.mineruAppeared === true };
});

// A new row pushed the newest log row up 80 px: log and pending glide from +80 px back to rest.
(function () {
  const world = makeWorld({});
  const anchor = makeElement('anchor', 500);
  world.log.lastElementChild = anchor;
  world.api.prepare();
  world.api.rise(makeElement('row'));
  anchor.top = 420;
  world.flushFrame();
  results.glide = { log: glideOf(world.log), pending: glideOf(world.pending) };
})();

// Only a moved row (no fresh rise) in the frame: no glide.
(function () {
  const world = makeWorld({});
  const anchor = makeElement('anchor', 500);
  world.log.lastElementChild = anchor;
  const moved = makeElement('moved'); moved.mineruAppeared = true;
  world.api.prepare(); world.api.rise(moved); anchor.top = 480; world.flushFrame();
  results.move_only = { glides: world.log.animations.length, rowAnimations: moved.animations.length };
})();

// A catch-up of more than three rows in one frame: rises are finished at once, no glide.
(function () {
  const world = makeWorld({});
  const anchor = makeElement('anchor', 500);
  world.log.lastElementChild = anchor;
  const rows = [1, 2, 3, 4].map(function (n) { return makeElement('row' + n); });
  world.api.prepare(); rows.forEach(function (row) { world.api.rise(row); });
  anchor.top = 100; world.flushFrame();
  results.big_batch = { allFinished: rows.every(function (row) { return row.animations[0].finished; }),
    glides: world.log.animations.length };
})();

// A shift taller than the scroller (a jump, not a step): no glide.
(function () {
  const world = makeWorld({ clientHeight: 300 });
  const anchor = makeElement('anchor', 900);
  world.log.lastElementChild = anchor;
  world.api.prepare(); world.api.rise(makeElement('row')); anchor.top = 100; world.flushFrame();
  results.too_far = { glides: world.log.animations.length };
})();

process.stdout.write(JSON.stringify(results));
