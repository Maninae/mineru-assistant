// What chat_cache.js puts into IndexedDB, on a minimal fake. Usage: node chat_cache_harness.js <static/js dir>.
'use strict';
const path = require('path');
const stored = [];
function settled(result) {
  const request = { result: result };
  setImmediate(function () { if (request.onsuccess) request.onsuccess({ target: request }); });
  return request;
}
const store = {
  put: function (value) { stored.push(value); return settled(); },
  count: function () { return settled(0); }, getAll: function () { return settled([]); }, get: function () { return settled(); },
};
const db = {
  transaction: function () {
    const tx = { objectStore: function () { return store; } };
    setTimeout(function () { if (tx.oncomplete) tx.oncomplete(); }, 5);
    return tx;
  },
};
global.window = { indexedDB: { open: function () { return settled(db); } } };
require(path.join(process.argv[2], 'chat_cache.js'));
const events = [
  { seq: 1, type: 'delivery', body: 'plain words', meta: { source: 'raw', push: true } },
  { seq: 2, type: 'delivery', body: 'link #TOKTOK', meta: { source: 'secret-command', push: true, sensitive: true } },
  { seq: 3, type: 'media', meta: { push: true, sensitive: true, media_id: 'a' } },
];
window.MineruChatCache.putEvents(events, {}).then(function () {
  process.stdout.write(JSON.stringify({ stored: stored, original: events[1].body }));
});
