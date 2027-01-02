// Runs the shipped chat_events.js on the stub DOM and counts appear-motion calls per append state.
// Usage: node chat_events_appear_harness.js <static/js dir>; prints one JSON object.
// Render, origin-row and ack modules are stubs: only appendRow's gating is under test here.
'use strict';
const path = require('path');
const { installDom } = require('./dom_stub');
const dom = installDom();

const calls = { prepare: 0, rise: [] };
window.MineruChatAppear = {
  prepare() { calls.prepare += 1; },
  rise(row) { calls.rise.push(row.name || row.tagName); },
};
function named(name) { const node = dom.document.createElement('div'); node.name = name; return node; }
window.MineruChatRender = {
  dayKey() { return 'day'; },
  buildDaySeparator() { return named('separator'); },
  buildAssistantRow(body) { return named('assistant:' + body); },
  buildNoticeRow(body) { return named('notice:' + body); },
  toolLinesOnly() { return []; },
};
window.MineruChatOriginRows = {
  applyMirroredEvent(event, ts, ctx) { ctx.appendRow(named('telegram:' + event.body), ts, 'assistant'); return true; },
};
window.MineruChatAckMarks = { applyAck() {} };
window.MineruChatMediaRender = { applyDeliveryMarker() {}, applyTranscript() {} };
require(path.join(process.argv[2], 'chat_delivery_rows.js'));
require(path.join(process.argv[2], 'chat_events.js'));

const log = named('chat-log');
function freshState() {
  return { replaying: false, logTarget: null, olderReplay: false, last: { dayKey: null, side: null, ts: 0, row: null },
    turns: new Map(), mirroredStatus: new Map(), owner: {
      applyMarker() {},
      rowForUserMsg(event) { results.prepare_before_user_row = results.prepare_before_user_row || calls.prepare > 0; return named('owner:' + event.body); },
    } };
}

function run(label, setup, events) {
  const state = freshState();
  setup(state);
  calls.prepare = 0; calls.rise = [];
  const applier = window.MineruChatEvents.create({ state: state, node() { return log; }, applyLockEvent() {} });
  applier.applyAll(events);
  results[label] = { prepare: calls.prepare, rise: calls.rise.slice() };
}

const results = {};
const reply = { type: 'bubble_final', body: 'hi', ts: 100, origin: 'webchat' };
const notice = { type: 'notice', body: '/maple started', ts: 101, origin: 'webchat', meta: {} };
run('live', function () {}, [reply, notice]);
run('replaying', function (state) { state.replaying = true; }, [reply, notice]);
run('older_fragment', function (state) { state.logTarget = named('fragment'); }, [reply]);
run('telegram_live', function () {}, [{ type: 'bubble_final', body: 'tg', ts: 102, origin: 'telegram' }]);
run('telegram_replaying', function (state) { state.replaying = true; },
  [{ type: 'bubble_final', body: 'tg', ts: 102, origin: 'telegram' }]);
run('imported', function () {}, [{ type: 'bubble_final', body: 'old', ts: 50, origin: 'import' }]);
run('user_msg_live', function () {}, [{ type: 'user_msg', body: 'echo', ts: 103, origin: 'webchat', meta: {} }]);
process.stdout.write(JSON.stringify(results));
