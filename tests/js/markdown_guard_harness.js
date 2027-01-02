// renderMarkdownSafe (api.js) with the vendored marked and a pass-through sanitizer.
// Usage: node markdown_guard_harness.js <static dir>. Prints {name: {ms, plain, html}}.
'use strict';
const fs = require('fs');
const path = require('path');
const { performance } = require('perf_hooks');
const { installDom } = require('./dom_stub');
installDom();
const staticDir = process.argv[2];
global.marked = require(path.join(staticDir, 'vendor', 'marked.min.js'));
global.DOMPurify = { sanitize: function (html) { return html; } };
(0, eval)(fs.readFileSync(path.join(staticDir, 'js', 'api.js'), 'utf8'));
const render = window.MineruApi.renderMarkdownSafe;

const cases = {
  links_never_closed: '[a]('.repeat(2000),
  links_then_parens: '[a]('.repeat(40) + '('.repeat(50000),
  links_on_many_lines: ('[a]('.repeat(99) + '\n').repeat(300),
  angle_links: '[a](< '.repeat(5000),
  emphasis_never_closed: '**a '.repeat(8000),
  long_run_without_links: 'x'.repeat(200000),
  hostile_markup: '<img src=x onerror=y>\n' + '[a]('.repeat(2000),
  many_links: '[a](https://x.example/z_(q)) and **bold** _it_\n'.repeat(3000),
  many_bullets: '* item (see [x](y))\n'.repeat(3000),
  bold_table: '| a | b |\n|--|--|\n' + '| **a** | *b* |\n'.repeat(3000),
};
const results = {};
Object.keys(cases).forEach(function (name) {
  const started = performance.now();
  const html = render(cases[name]);
  results[name] = { ms: performance.now() - started, parsed: /<(a|strong|li|td)[ >]/.test(html), head: html.slice(0, 60) };
});
process.stdout.write(JSON.stringify(results));
