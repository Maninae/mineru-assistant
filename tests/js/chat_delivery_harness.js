// Announcements from scripts through the shipped chat_events.js, chat_history_rows.js and
// chat_delivery_rows.js on the stub DOM. Usage: node chat_delivery_harness.js <static/js dir>.
// The render modules are stubs that record what they were asked to draw.
'use strict';
const path = require('path');
const { installDom } = require('./dom_stub');
const dom = installDom();
const jsDir = process.argv[2];

const NOW = Date.now() / 1000;   // a turn with no event for 15 minutes counts as over
const UNPARSEABLE = '> nested too deep';
const touched = [];   // every call that would change turn, lock, mark or owner state
function touch(name) { return function () { touched.push(name); }; }
function rowOf(kind, fields) {
  const row = dom.document.createElement('div');
  row.className = 'chat-row assistant';
  row.drawn = Object.assign({ kind: kind }, fields);
  return row;
}
window.MineruChatAppear = { prepare() {}, rise() {} };
window.MineruChatRender = {
  dayKey() { return 'day'; },
  buildDaySeparator() { const node = dom.document.createElement('div'); node.className = 'chat-day'; return node; },
  buildAssistantRow(body, ts, copySource) {
    if (body === UNPARSEABLE) throw new RangeError('Maximum call stack size exceeded');
    return rowOf('markdown', { body: body, copy: copySource === undefined ? body : copySource });
  },
  buildPlainAssistantRow(body) { return rowOf('plain', { body: body }); },
  buildMarkdownBubble(body) { return { markdown: body }; },
  buildNoticeRow(body) { return rowOf('notice', { body: body }); },
  buildStatusGroup: touch('status'),
  toolLinesOnly() { return []; },
};
window.MineruChatMediaRender = {
  buildMediaEventRow(event, ts, caption) { return rowOf('media', { body: event.body || null, caption: caption || null }); },
  applyDeliveryMarker: touch('marker'), applyTranscript: touch('transcript'),
};
window.MineruChatAckMarks = { applyAck: touch('ack') };
window.MineruChatOriginRows = {};
require(path.join(jsDir, 'chat_delivery_rows.js'));
require(path.join(jsDir, 'chat_events.js'));
require(path.join(jsDir, 'chat_history_rows.js'));

function describe(row) {
  return row && Object.assign({ side: row.dataset.side, origin: row.dataset.origin || null,
    announcement: row.classList.contains('announcement'), grouped: row.classList.contains('grouped') }, row.drawn);
}

function runLive(events) {
  const log = dom.document.createElement('div');
  const state = { replaying: false, logTarget: null, last: { dayKey: null, side: null, ts: 0, row: null },
    turns: new Map(), mirroredStatus: new Map(), owner: { applyMarker: touch('marker') } };
  const applier = window.MineruChatEvents.create({ state: state, node() { return log; }, applyLockEvent: touch('lock') });
  touched.length = 0;
  const added = applier.applyAll(events);
  return { added: added, rows: log.children.filter((n) => n.drawn).map(describe), touched: touched.slice(),
    turns: Array.from(state.turns.keys()), live: applier.sweepTurns() };
}

const delivery = (body, extra) => Object.assign({ type: 'delivery', origin: 'delivery', ts: NOW - 9, seq: 2, body: body,
  meta: { source: 'raw', push: true } }, extra);
const photo = (body, meta) => ({ type: 'media', origin: 'delivery', ts: NOW - 9, seq: 2, body: body,
  meta: Object.assign({ media_id: 'a'.repeat(24), kind: 'photo' }, meta) });
const reply = (ts, body) => ({ type: 'bubble_final', origin: 'webchat', turn_id: 'turn-1', ts: ts, body: body });
const hostile = delivery('claims a turn', { turn_id: 'turn-9',
  meta: { lock: 'unlocked', undelivered: 'client-0001', transcript: { text: 'x' }, level: 'warning' } });

const samples = {
  text: delivery('**Done**\n\\- 3 of 4'),
  blank: delivery('  \n'),
  no_body: delivery(undefined),
  unparseable: delivery(UNPARSEABLE),
  new_photo: photo('Maple \\*done\\*', { push: false }),
  old_photo: photo('kept *as is*', {}),
  bare_photo: photo(undefined, { push: true }),
};
const out = {
  between_replies: runLive([{ type: 'turn_start', turn_id: 'turn-1', ts: NOW - 11 }, reply(NOW - 10, 'one'), delivery('note'), reply(NOW - 8, 'two')]),
  two_in_a_row: runLive([delivery('first'), delivery('second', { ts: NOW - 8 })]),
  hostile: runLive([hostile]),
  live: {}, history: {}, readable: {},
};
Object.keys(samples).forEach(function (name) {
  out.live[name] = runLive([samples[name]]);
  out.history[name] = describe(window.MineruChatHistoryRows.buildHistoryRow(samples[name]));
});
const readable = window.MineruChatDeliveryRows.readableText;
out.readable = {
  escapes: readable('Dailies \\*done\\* in a\\_\n\\- 3 \\[ok\\] \\<tag> \\\\ <https://x.io/a_b>.'),
  code_kept: readable('`a\\*b` and\n```\n\\d+ <https://x.io>\n```\n\\*'),
  spaces: readable('\u00a0\u00a0indented\u200b'),
  markdown_kept: readable('**bold** [docs](https://x.io) <b>'),
};
process.stdout.write(JSON.stringify(out));
