// Runs chat_appear.js under node against tiny stubs and prints one JSON object of scenario results.
// Usage: node chat_appear_harness.js <static/js dir>
// Each scenario loads the script into a fresh context (own matchMedia, document.hidden, clock, frames).
// Rows carry a layout `offsetTop` the scenario moves by hand to play the browser's relayout.
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(process.argv[2], 'chat_appear.js'), 'utf8');

function makeRow(name, offsetTop) {
  return {
    name: name, offsetTop: offsetTop, offsetHeight: 50, animations: [],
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
  const listeners = {};
  const clock = { now: 1000 };
  const log = { children: [] };
  const pending = { children: [] };
  const scroller = { clientHeight: options.clientHeight || 700, scrollHeight: 2000, scrollTop: options.scrolledUp ? 900 : 1300 };
  const byId = { 'chat-log': log, 'chat-pending': pending, 'chat-scroll': scroller };
  const window = {
    matchMedia() { return { matches: !!options.reducedMotion }; },
    requestAnimationFrame(callback) { frames.push(callback); return frames.length; },
    // A running motion reads as its first keyframe unless the scenario set `computed` (mid-flight).
    getComputedStyle(row) {
      if (row.computed) return row.computed;
      const live = row.animations.filter(function (r) { return !r.cancelled && !r.finished; }).pop();
      return live ? { transform: live.keyframes[0].transform, opacity: String(live.keyframes[0].opacity == null ? 1 : live.keyframes[0].opacity) }
                  : { transform: 'none', opacity: '1' };
    },
  };
  const document = {
    hidden: !!options.hidden,
    getElementById(id) { return byId[id] || null; },
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
  };
  function Element() {}
  Element.prototype.animate = function () {};
  const context = { window: window, document: document, Element: Element, Date: { now() { return clock.now; } } };
  vm.createContext(context);
  vm.runInContext(source, context);
  // Two settled log rows on screen (viewport tops 100 and 300 once scrollTop is subtracted).
  const a = makeRow('A', 1400);
  const b = makeRow('B', 1600);
  log.children.push(a, b);
  return {
    api: window.MineruChatAppear, log: log, pending: pending, clock: clock, document: document, a: a, b: b,
    shift(rows, px) { rows.forEach(function (row) { row.offsetTop += px; }); },
    flushFrame() { frames.splice(0).forEach(function (callback) { callback(); }); },
    fire(name) { (listeners[name] || []).forEach(function (fn) { fn(); }); },
  };
}

// The start transform of the row's latest motion that is not a plain rise; null when it only rose or never moved.
function glideFrom(row) {
  const moves = row.animations.filter(function (record) { return record.keyframes[0].transform !== 'translateY(10px) scale(0.96)'; });
  return moves.length ? moves[moves.length - 1].keyframes[0].transform : null;
}

const results = {};

(function () {
  const world = makeWorld({});
  const row = makeRow('row', 1800);
  world.api.prepare(); world.log.children.push(row); world.api.rise(row); world.api.rise(row); world.flushFrame();
  const first = row.animations[0];
  results.rise_once = { count: row.animations.length, keyframes: first.keyframes, duration: first.options.duration };
})();

['reducedMotion', 'hidden'].forEach(function (flag) {
  const options = {}; options[flag] = true;
  const world = makeWorld(options);
  const row = makeRow('row', 1800);
  world.api.prepare(); world.log.children.push(row); world.api.rise(row);
  world.shift([world.a, world.b], -60); world.flushFrame();
  results['no_motion_' + flag] = { rowAnimations: row.animations.length, glides: world.a.animations.length,
    marked: row.mineruAppeared === true };
});

// A send: the new pending row pushes both log rows up 60 px; it comes up from 60 px lower with them.
(function () {
  const world = makeWorld({});
  const sent = makeRow('sent', 1740);
  world.api.prepare(); world.pending.children.push(sent); world.api.rise(sent);
  world.shift([world.a, world.b], -60); world.flushFrame();
  const sentMotion = sent.animations[sent.animations.length - 1];
  results.send = { a: glideFrom(world.a), b: glideFrom(world.b), sent: sentMotion.keyframes[0],
    sentRiseReplaced: sent.animations[0].cancelled };
})();

// A reply lands in the log above a pending row: rows above move 80 px, the pending row stays put.
(function () {
  const world = makeWorld({});
  const waiting = makeRow('waiting', 1800);
  world.pending.children.push(waiting);
  const reply = makeRow('reply', 1720);
  world.api.prepare(); world.log.children.push(reply); world.api.rise(reply);
  world.shift([world.a, world.b], -80); world.flushFrame();
  results.reply_above_pending = { a: glideFrom(world.a), reply: glideFrom(reply), replyMotions: reply.animations.length,
    waiting: glideFrom(waiting) };
})();

// A confirmed send regroups the row above it: rows above drop 20 px and glide; the confirmed row stays.
(function () {
  const world = makeWorld({});
  const sent = makeRow('sent', 1800); sent.mineruAppeared = true;
  world.pending.children.push(sent);
  world.api.prepare();
  world.pending.children.splice(0); world.log.children.push(sent); world.api.rise(sent);   // the echo moves it
  world.shift([world.a, world.b], 20); world.flushFrame();
  results.confirm_regroup = { a: glideFrom(world.a), b: glideFrom(world.b), sent: glideFrom(sent),
    sentRises: sent.animations.length };
})();

// Older rows inserted at the top with a scroll correction in the same frame: on-screen rows hold still.
(function () {
  const world = makeWorld({});
  const reply = makeRow('reply', 1800);
  world.api.prepare();
  world.log.children.unshift(makeRow('older', 1350));
  world.log.children.push(reply); world.api.rise(reply);
  world.shift([world.a, world.b], -50); world.flushFrame();
  results.top_insert = { a: glideFrom(world.a), older: world.log.children[0].animations.length };
})();

(function () {
  const world = makeWorld({ scrolledUp: true });
  const reply = makeRow('reply', 1800);
  world.api.prepare(); world.log.children.push(reply); world.api.rise(reply);
  world.shift([world.a, world.b], -40); world.flushFrame();
  results.scrolled_up = { glides: world.a.animations.length };
})();

(function () {
  const world = makeWorld({});
  const reply = makeRow('reply', 1800);
  world.api.prepare(); world.log.children.push(reply); world.api.rise(reply);
  world.shift([world.a, world.b], -80);
  world.clock.now += 5000; world.flushFrame();
  results.stale_frame = { glides: world.a.animations.length, riseFinished: reply.animations[0].finished };
})();

// A second shift while A's glide (from 40 px) is halfway: the new glide starts from 20 + 50.
(function () {
  const world = makeWorld({});
  const first = makeRow('first', 1800);
  world.api.prepare(); world.log.children.push(first); world.api.rise(first);
  world.shift([world.a, world.b], -40); world.flushFrame();
  world.a.computed = { transform: 'matrix(1, 0, 0, 1, 0, 20)', opacity: '1' };   // halfway through its 40 px glide
  const second = makeRow('second', 1800);
  world.api.prepare(); world.log.children.push(second); world.api.rise(second);
  world.shift([world.a, world.b], -50); world.flushFrame();
  const aGlides = world.a.animations;
  results.overlap = { firstCancelled: aGlides[0].cancelled, second: glideFrom(world.a) };
})();

(function () {
  const world = makeWorld({});
  const rows = [1, 2, 3, 4].map(function (n) { return makeRow('row' + n, 1700 + n * 50); });
  world.api.prepare(); rows.forEach(function (row) { world.log.children.push(row); world.api.rise(row); });
  world.shift([world.a, world.b], -200); world.flushFrame();
  results.big_batch = { allFinished: rows.every(function (row) { return row.animations[0].finished; }),
    glides: world.a.animations.length };
})();

(function () {
  const world = makeWorld({ clientHeight: 300 });
  const reply = makeRow('reply', 1800);
  world.api.prepare(); world.log.children.push(reply); world.api.rise(reply);
  world.shift([world.a, world.b], -800); world.flushFrame();
  results.too_far = { glides: world.a.animations.length };
})();

// Hiding the page settles everything: rises finish, glides are dropped.
(function () {
  const world = makeWorld({});
  const reply = makeRow('reply', 1800);
  world.api.prepare(); world.log.children.push(reply); world.api.rise(reply);
  world.shift([world.a, world.b], -60); world.flushFrame();
  world.document.hidden = true; world.fire('visibilitychange');
  results.hide_settles = { replyMotionFinished: reply.animations[reply.animations.length - 1].finished,
    glideFinished: world.a.animations[0].finished };
})();

// A row a screen below the viewport stays off screen through the whole shift: no animation for it.
(function () {
  const world = makeWorld({});
  const far = makeRow('far', 2700);   // viewport top 1400, the screen is 700 tall
  world.log.children.push(far);
  const sent = makeRow('sent', 2760);
  world.api.prepare(); world.pending.children.push(sent); world.api.rise(sent);
  world.shift([world.a, world.b, far], -60); world.flushFrame();
  results.offscreen_skipped = { far: far.animations.length, a: glideFrom(world.a) };
})();

process.stdout.write(JSON.stringify(results));
