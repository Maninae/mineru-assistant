// Builds photo rows with app/static/js/chat_media_render.js on the stub DOM: the one-bubble card,
// the 1:1 cap reserved from stored dimensions, and the top crop for portraits.
// Usage: node chat_media_card_harness.js <static/js dir>; prints one JSON object.
'use strict';
const path = require('path');
const { installDom } = require('./dom_stub');

const jsDir = process.argv[2];
installDom();
window.MineruChatMediaTray = { formatDuration: String, formatSize: String };
window.MineruChatMediaQueue = { loadAudio() {}, loadPhoto() {}, loadVideo() {}, currentSource() { return ''; } };
window.MineruChatRender = {
  el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  },
  buildMeta() { const meta = document.createElement('div'); meta.className = 'chat-meta'; return meta; },
  attachStamp(row) { const stamp = document.createElement('div'); stamp.className = 'chat-stamp'; row.appendChild(stamp); return stamp; },
};
require(path.join(jsDir, 'chat_media_render.js'));
const M = window.MineruChatMediaRender;
const id = (n) => String(n).padStart(24, 'a');
const photo = (n, w, h) => ({ media_id: id(n), kind: 'photo', width: w, height: h });

function describe(row) {
  const card = row.children.find((c) => c.classes.has('chat-media-card')) || null;
  const tiles = row.querySelectorAll('.chat-photo-tile');
  return {
    rowChildren: row.children.map((c) => c.className),
    cardChildren: card ? card.children.map((c) => c.className) : null,
    tileAspects: tiles.map((t) => t.style.aspectRatio || null),
    tallImages: row.querySelectorAll('.chat-photo-img').map((img) => img.classes.has('tall')),
  };
}

const out = {
  portrait_caption: describe(M.buildOwnerMediaRow('A tall one', 100, [photo(1, 1206, 2622)], 'client-0001')),
  wide_no_caption: describe(M.buildOwnerMediaRow('', 100, [photo(2, 2000, 900)], 'client-0002')),
  panorama: describe(M.buildOwnerMediaRow('', 100, [photo(3, 4000, 500)], 'client-0003')),
  unknown_size: describe(M.buildOwnerMediaRow('', 100, [{ media_id: id(4), kind: 'photo' }], 'client-0004')),
  two_photos: describe(M.buildOwnerMediaRow('Two', 100, [photo(5, 900, 1600), photo(6, 1600, 900)], 'client-0005')),
  assistant_event: describe(M.buildMediaEventRow({ body: 'Here', meta: { media_id: id(7), kind: 'photo', width: 600, height: 1200 } }, 100)),
};
process.stdout.write(JSON.stringify(out));
