// Runs app/static/js/chat_step_lines.js (and chat_render.js's step block) on the stub DOM.
// Usage: node chat_step_lines_harness.js <static/js dir>; prints one JSON object.
'use strict';
const path = require('path');
const { installDom } = require('./dom_stub');

const jsDir = process.argv[2];
installDom();
require(path.join(jsDir, 'chat_step_lines.js'));
const S = window.MineruChatStepLines;

// The labels Landline's tool-status formatter emits today, plus names it may emit later.
const tool = (label, code, n) => ({ kind: 'tool', label, code: code === undefined ? null : code, repeat_count: n || 1 });
const samples = {
  shell: tool('Shell', 'git status'),
  read_memory: tool('\uD83D\uDCC2 Read', 'memory/daily/2026-12-27.md'),
  image: tool('\uD83D\uDDBC Reading image'),
  skill: tool('\uD83D\uDCD6 Skill', 'systematic-debugging'),
  slash_skill: tool('\u26A1 Skill', '/commit'),
  subagent: tool('\uD83D\uDD00 Subagent: "Check the disk"'),
  subagent_bare: tool('\uD83D\uDD00 Subagent launched'),
  edit: tool('\u270F\uFE0F Edit', '~/Developer/app/static/js/chat.js'),
  write: tool('\uD83D\uDCDD Write', 'reports/x.md'),
  web_search: tool('\uD83C\uDF10 Search', 'iOS swipe timestamps'),
  web_fetch: tool('\uD83C\uDF10 support.apple.com'),
  grep: tool('Grep', 'TODO'),
  unknown: tool('Something new', 'detail'),
  hostile: { kind: 'tool', label: { toString() { throw new Error('x'); } }, code: 7, repeat_count: 'many' },
  empty: {},
};
const described = {};
Object.keys(samples).forEach((key) => { described[key] = S.describeStepLine(samples[key]); });

const merged = S.mergeStepLines([
  tool('Shell', 'a'), tool('Shell', 'b', 2), tool('Shell', 'a'), tool('\uD83D\uDCC2 Read', 'x/y.md'), tool('Shell', 'c'),
].map(S.describeStepLine));

function texts(node) { return node.children.map((child) => ({ cls: child.className, text: child.textContent, tag: child.tagName })); }
const item = S.buildStepItem({ kind: 'shell', label: 'Shell', count: 3, detail: 'git status' });
const plain = S.buildStepItem({ kind: 'image', label: 'Reading image', count: 1, detail: '' });

// The render module's block: always open (no <details>), redrawn per batch with merging.
window.MineruApi = { renderMarkdownSafe: (s) => s, decorateReaderLinks() {} };
require(path.join(jsDir, 'chat_render.js'));
const R = window.MineruChatRender;
const group = R.buildStatusGroup();
R.appendStatusLines(group, [tool('Shell', 'one'), { kind: 'notice', label: 'not a step' }]);
R.appendStatusLines(group, [tool('Shell', 'two'), tool('\uD83C\uDF10 example.com')]);
const list = group.querySelector('.chat-status-list');
R.setStatusLive(group, true);

process.stdout.write(JSON.stringify({
  described, merged,
  item: { kind: item.dataset.kind, parts: texts(item) },
  plain: { parts: texts(plain) },
  group: { tag: group.tagName, role: group.attributes.role, items: list.children.map((li) => texts(li).map((p) => p.text)),
    live: group.classList.contains('live') },
}));
