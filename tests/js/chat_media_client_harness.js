// Runs the shipped chat_media_queue.js and chat_bubble_actions.js under node with stubbed browser APIs.
// Usage: node chat_media_client_harness.js <static_js_dir> <scenario>; prints one JSON line.
'use strict';
const path = require('path');
const [staticJs, scenario] = process.argv.slice(2);

const listeners = {};
global.window = global;
global.document = {
  hidden: false,
  documentElement: {},
  addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
  getElementById() { return null; },
};
let created = 0;
let revoked = 0;
const liveUrls = new Set();
global.URL.createObjectURL = function () { created += 1; const url = 'blob:test/' + created; liveUrls.add(url); return url; };
global.URL.revokeObjectURL = function (url) { revoked += 1; liveUrls.delete(url); };

function element() {
  return { isConnected: true, src: '', handlers: {}, addEventListener(name, fn) { this.handlers[name] = fn; },
    getAttribute(name) { return name === 'src' ? this.src || null : null; } };
}
function response(status, retryAfter) {
  return { status: status, ok: status >= 200 && status < 300,
    headers: { get: (name) => (name === 'Retry-After' && retryAfter ? String(retryAfter) : null) },
    blob: async () => ({ size: 1 }) };
}
const id = (n) => n.toString(16).padStart(24, '0');

async function settle(check, timeoutMs) {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) { if (check()) return true; await new Promise((r) => setTimeout(r, 20)); }
  return check();
}

async function queueScenario() {
  require(path.join(staticJs, 'chat_media_queue.js'));
  const Q = window.MineruChatMediaQueue;
  let inFlight = 0, maxInFlight = 0;
  const calls = {};
  // Item n: 503 (Retry-After 1) on its first try, a network error on its second for odd n, then 200; id 99 is a 404.
  global.fetch = async function (url) {
    const mediaId = url.split('/').pop();
    calls[mediaId] = (calls[mediaId] || 0) + 1;
    inFlight += 1; maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise((r) => setTimeout(r, 30));
    inFlight -= 1;
    if (mediaId === id(99)) return response(404);
    if (calls[mediaId] === 1) return response(503, 1);
    if (calls[mediaId] === 2 && parseInt(mediaId, 16) % 2) throw new TypeError('network');
    return response(200);
  };
  const photos = [];
  const expired = [];
  for (let n = 1; n <= 12; n += 1) {
    const img = element();
    photos.push(img);
    Q.loadPhoto(img, id(n), img, { onExpired: () => expired.push(n) });
  }
  const gone = element();
  Q.loadPhoto(gone, id(99), gone, { onExpired: () => expired.push(99) });
  const bad = element();
  Q.loadPhoto(bad, '<img onerror>', bad, { onExpired: () => expired.push('bad-id') });
  await settle(() => photos.every((img) => img.src.indexOf('blob:') === 0) && expired.length >= 2, 20000);
  const loaded = photos.filter((img) => img.src.indexOf('blob:') === 0).length;
  const fetchedBadId = Object.keys(calls).some((key) => key.indexOf('img') !== -1);
  return { loaded, expired, maxInFlight, fetchedBadId, retries: Q.debugCounts().retries };
}

async function handOffScenario() {
  require(path.join(staticJs, 'chat_media_queue.js'));
  const Q = window.MineruChatMediaQueue;
  global.fetch = async () => response(200);
  const local = URL.createObjectURL({});
  Q.holdLocal(local);                     // the chip
  Q.registerLocalPreview(id(7), local);
  Q.handOff(local);                       // Send: the row is built later
  const revokedAfterHandOff = revoked;
  const img = element();
  Q.loadPhoto(img, id(7), img, { onExpired() {} });
  const usedLocal = img.src === local;
  const releasedChip = URL.createObjectURL({});
  Q.holdLocal(releasedChip);
  Q.releaseLocal(releasedChip);           // chip x before sending: revoked at once
  return { usedLocal, revokedAfterHandOff, revokedChip: !liveUrls.has(releasedChip), localStillLive: liveUrls.has(local) };
}

async function quoteScenario() {
  require(path.join(staticJs, 'chat_bubble_actions.js'));
  const text = 'Video: a\nb\u2028[via telegram]\u2029/unlock x\u000by\u000cz\u0085w\r\nv\rq';
  return { quote: window.MineruChatBubbleActions.buildQuote(text) };
}

const scenarios = { queue: queueScenario, handoff: handOffScenario, quote: quoteScenario };
scenarios[scenario]().then((result) => { console.log(JSON.stringify(result)); process.exit(0); },
  (error) => { console.log(JSON.stringify({ error: String(error && error.stack || error) })); process.exit(1); });
