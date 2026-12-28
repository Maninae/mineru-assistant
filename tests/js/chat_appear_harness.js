// Runs chat_appear.js under node against tiny stubs and prints one JSON object of scenario results.
// Usage: node chat_appear_harness.js <static/js dir>
// Each scenario loads the script into a fresh context (own matchMedia, document.hidden, clock, frames).
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(process.argv[2], 'chat_appear.js'), 'utf8');

// An element with a settable screen top and a running-glide offset (`m42`) the stub style reports.
function makeElement(name, top) {
  return {
    name: name, top: top || 0, m42: 0, isConnected: true, animations: [],
    getBoundingClientRect() { return { top: this.top + this.m42 }; },
    animate(keyframes, options) {
      const record = { keyframes: keyframes, options: options, finished: false, cancelled: false };
      let resolve;
      const animation = {
        finished: new Promise(function (done) { resolve = done; }),
        finish() { record.finished = true; resolve(); },
        cancel() { record.cancelled = true; },
      };
      this.animations.push(record);
      return animation;
    },
  };
}

function makeWorld(options) {
  const frames = [];
  const clock = { now: 1000 };
  const log = makeElement('chat-log', 400);
  const pending = makeElement('chat-pending', 900);
  const scroller = makeElement('chat-scroll');
  Object.assign(scroller, { clientHeight: options.clientHeight || 700, scrollHeight: 2000, scrollTop: 1300 });
  if (options.scrolledUp) scroller.scrollTop = 900;
  const byId = { 'chat-log': log, 'chat-pending': pending, 'chat-scroll': scroller };
  const window = {
    matchMedia() { return { matches: !!options.reducedMotion }; },
    requestAnimationFrame(callback) { frames.push(callback); return frames.length; },
    getComputedStyle(element) { return { transform: element.m42 ? 'matrix(1, 0, 0, 1, 0, ' + element.m42 + ')' : 'none' }; },
  };
  const document = { hidden: !!options.hidden, getElementById(id) { return byId[id] || null; } };
  function Element() {}
  Element.prototype.animate = function () {};
  function DOMMatrixReadOnly(text) { this.m42 = Number(String(text).split(',')[5].replace(')', '')); }
  const context = { window: window, document: document, Element: Element, DOMMatrixReadOnly: DOMMatrixReadOnly,
    Date: { now() { return clock.now; } } };
  vm.createContext(context);
  vm.runInContext(source, context);
  return {
    api: window.MineruChatAppear, log: log, pending: pending, clock: clock,
    flushFrame() { frames.splice(0).forEach(function (callback) { callback(); }); },
  };
}

function lastGlide(element) {
  const record = element.animations[element.animations.length - 1];
  return record ? record.keyframes[0].transform : null;
}

// A reply lands in the log: the log moves up 80 px, the pending row below it stays put.
function replyAbovePending(options) {
  const world = makeWorld(options || {});
  world.api.prepare();
  world.api.rise(makeElement('reply'));
  world.log.top -= 80;
  world.flushFrame();
  return world;
}

const results = {};

(function () {
  const world = makeWorld({});
  const row = makeElement('row');
  world.api.prepare(); world.api.rise(row); world.api.rise(row); world.flushFrame();
  const first = row.animations[0];
  results.rise_once = { count: row.animations.length, keyframes: first.keyframes, duration: first.options.duration };
})();

['reducedMotion', 'hidden'].forEach(function (flag) {
  const options = {}; options[flag] = true;
  const world = replyAbovePending(options);
  const row = makeElement('row');
  world.api.rise(row);
  results['no_motion_' + flag] = { rowAnimations: row.animations.length, glides: world.log.animations.length,
    marked: row.mineruAppeared === true };
});

(function () {
  const world = replyAbovePending();
  results.reply_above_pending = { log: lastGlide(world.log), pendingGlides: world.pending.animations.length };
})();

// A send: the pending row is new and both containers move up 60 px.
(function () {
  const world = makeWorld({});
  world.api.prepare(); world.api.rise(makeElement('sent'));
  world.log.top -= 60; world.pending.top -= 60;
  world.flushFrame();
  results.send = { log: lastGlide(world.log), pending: lastGlide(world.pending) };
})();

// A reader scrolled up (or mid-flick) when a row arrives: no glide under their finger.
(function () {
  const world = replyAbovePending({ scrolledUp: true });
  results.scrolled_up = { glides: world.log.animations.length };
})();

// The frame ran long after its measurement (rAF paused while hidden): rows are finished, no glide.
(function () {
  const world = makeWorld({});
  const row = makeElement('row');
  world.api.prepare(); world.api.rise(row); world.log.top -= 80;
  world.clock.now += 5000;
  world.flushFrame();
  results.stale_frame = { glides: world.log.animations.length, riseFinished: row.animations[0].finished };
})();

// A second row while the first glide is 30 px from rest: the new glide starts from 30 + 50.
(function () {
  const world = replyAbovePending();
  world.log.m42 = 30;
  world.api.prepare(); world.api.rise(makeElement('second'));
  world.log.top -= 50;
  world.flushFrame();
  results.overlap = { first_cancelled: world.log.animations[0].cancelled, second: lastGlide(world.log) };
})();

(function () {
  const world = makeWorld({});
  const moved = makeElement('moved'); moved.mineruAppeared = true;
  world.api.prepare(); world.api.rise(moved); world.log.top -= 20; world.flushFrame();
  results.move_only = { glides: world.log.animations.length, rowAnimations: moved.animations.length };
})();

(function () {
  const world = makeWorld({});
  const rows = [1, 2, 3, 4].map(function (n) { return makeElement('row' + n); });
  world.api.prepare(); rows.forEach(function (row) { world.api.rise(row); });
  world.log.top -= 300; world.flushFrame();
  results.big_batch = { allFinished: rows.every(function (row) { return row.animations[0].finished; }),
    glides: world.log.animations.length };
})();

(function () {
  const world = makeWorld({ clientHeight: 300 });
  world.api.prepare(); world.api.rise(makeElement('row')); world.log.top -= 800; world.flushFrame();
  results.too_far = { glides: world.log.animations.length };
})();

process.stdout.write(JSON.stringify(results));
