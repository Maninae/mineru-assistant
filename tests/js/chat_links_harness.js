// Runs the pure path rules of app/static/js/chat_links.js under node (no DOM needed).
// Usage: node chat_links_harness.js <static/js dir> '<json list of strings>'; prints one JSON line:
// for each input, the linked paths as [text, kind, source|feedId, relpath|filename].
'use strict';
const fs = require('fs');
const path = require('path');
const [, , jsDir, inputsJson] = process.argv;
global.window = { MineruApi: {} };
eval(fs.readFileSync(path.join(jsDir, 'chat_links.js'), 'utf8'));
const links = window.MineruChatLinks;
links.setFeedDirsForTest({ briefs_morning: 'morning', briefs_news: 'news' });
function describe(item) {
  const t = item.target;
  return [item.text, t.kind, t.source || t.feedId, t.relpath || t.filename];
}
const inputs = JSON.parse(inputsJson);
const out = inputs.map(function (text) {
  if (text.indexOf('IMG:') === 0) {
    const t = links.resolvePathString(text.slice(4));
    return t ? [[text.slice(4), t.kind, t.source || t.feedId, t.relpath || t.filename]] : [];
  }
  return links.findPathLinks(text).map(describe);
});
console.log(JSON.stringify(out));
