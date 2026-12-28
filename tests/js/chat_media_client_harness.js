// Runs the shipped chat_media_queue.js and chat_bubble_actions.js under node with stubbed browser APIs.
// Elements are plain objects; set `isConnected = false` and call removeNodes() to stand in for a removal.
// Usage: node chat_media_client_harness.js <static_js_dir> <scenario>; prints one JSON line.
'use strict';
const path = require('path');
const [staticJs, scenario] = process.argv.slice(2);

const listeners = {};
const mutationCallbacks = [];
global.MutationObserver = class { constructor(callback) { mutationCallbacks.push(callback); } observe() {} };
function removeNodes() { mutationCallbacks.forEach((callback) => callback([{ removedNodes: [1] }])); }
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

function loadQueue() {
  require(path.join(staticJs, 'chat_media_queue.js'));
  return window.MineruChatMediaQueue;
}

// Five elements show one media id: one fetch, one blob URL, revoked only with the last element.
async function sharedBlobScenario() {
  const Q = loadQueue();
  let fetches = 0;
  global.fetch = async () => { fetches += 1; await new Promise((r) => setTimeout(r, 30)); return response(200); };
  const images = [];
  for (let n = 0; n < 5; n += 1) {
    const img = element();
    images.push(img);
    Q.loadPhoto(img, id(5), img, { onExpired() {} });
  }
  await settle(() => images.every((img) => img.src.indexOf('blob:') === 0), 5000);
  const late = element();
  Q.loadPhoto(late, id(5), late, { onExpired() {} });   // built after the fetch finished
  images.push(late);
  const distinct = new Set(images.map((img) => img.src)).size;
  images.slice(0, 5).forEach((img) => { img.isConnected = false; });
  removeNodes();
  const revokedWhileOneShows = revoked;
  late.isConnected = false;
  removeNodes();
  return { fetches, distinct, created, revokedWhileOneShows, revokedAtEnd: revoked };
}

// A 401: the page is told once and the queue fetches nothing more.
async function unauthorizedScenario() {
  const Q = loadQueue();
  let fetches = 0;
  let told = 0;
  Q.setUnauthorizedHandler(() => { told += 1; });
  global.fetch = async () => { fetches += 1; return response(401); };
  const expired = [];
  for (let n = 1; n <= 6; n += 1) {
    const img = element();
    Q.loadPhoto(img, id(n), img, { onExpired: () => expired.push(n) });
  }
  await new Promise((r) => setTimeout(r, 1500));
  const afterStop = element();
  Q.loadPhoto(afterStop, id(40), afterStop, { onExpired() {} });
  await new Promise((r) => setTimeout(r, 300));
  return { fetches, told, expired, stopped: Q.debugCounts().stopped, queued: Q.debugCounts().queued };
}

// The optimistic row fetches before its send got a 200: the 404 waits for that send, then loads.
async function awaitSendScenario() {
  const Q = loadQueue();
  let sent = false;
  const calls = { parked: 0, racing: 0, history: 0 };
  let releaseRacing = null;
  global.fetch = async (url) => {
    const mediaId = url.split('/').pop();
    if (mediaId === id(1)) { calls.parked += 1; return response(sent ? 200 : 404); }
    if (mediaId === id(2)) {   // in flight while the send's 200 arrives, answered 404 after it
      calls.racing += 1;
      if (calls.racing === 1) { await new Promise((r) => { releaseRacing = r; }); return response(404); }
      return response(200);
    }
    calls.history += 1;
    return response(404);
  };
  const expired = [];
  Q.awaitSend([id(1), id(2)]);
  const parkedImg = element();
  Q.loadPhoto(parkedImg, id(1), parkedImg, { onExpired: () => expired.push('parked') });
  const racingImg = element();
  Q.loadPhoto(racingImg, id(2), racingImg, { onExpired: () => expired.push('racing') });
  const historyImg = element();
  Q.loadPhoto(historyImg, id(3), historyImg, { onExpired: () => expired.push('history') });
  await new Promise((r) => setTimeout(r, 300));
  const parkedBeforeSend = Q.debugCounts().parked;
  sent = true;
  Q.markSent([id(1), id(2)]);
  releaseRacing();
  await settle(() => parkedImg.src.indexOf('blob:') === 0 && racingImg.src.indexOf('blob:') === 0, 5000);
  return { expired, parkedBeforeSend, calls, parkedLoaded: parkedImg.src.indexOf('blob:') === 0,
    racingLoaded: racingImg.src.indexOf('blob:') === 0 };
}

// The first four bodies break mid-read: the next fetch runs alone; after it succeeds, four again.
async function slowLinkScenario() {
  const Q = loadQueue();
  let inFlight = 0;
  let calls = 0;
  let fifthRunning = false;
  let alongsideFifth = 0;
  global.fetch = async () => {
    calls += 1;
    const call = calls;
    inFlight += 1;
    if (call === 5) fifthRunning = true;
    if (fifthRunning) alongsideFifth = Math.max(alongsideFifth, inFlight);
    await new Promise((r) => setTimeout(r, 40));
    inFlight -= 1;
    if (call === 5) fifthRunning = false;
    if (call <= 4) {
      return { status: 200, ok: true, headers: { get: () => null }, blob: async () => { throw new TypeError('body cut'); } };
    }
    return response(200);
  };
  const images = [];
  for (let n = 1; n <= 9; n += 1) {
    const img = element();
    images.push(img);
    Q.loadPhoto(img, id(n), img, { onExpired() {} });
  }
  await settle(() => images.every((img) => img.src.indexOf('blob:') === 0), 20000);
  return { alongsideFifth, limitAtEnd: Q.debugCounts().concurrencyLimit, loaded: images.filter((img) => img.src).length };
}

// A video tile removed before it came near view: its IntersectionObserver is disconnected.
async function nearWatcherScenario() {
  let disconnects = 0;
  global.IntersectionObserver = class {
    constructor() {}
    observe() {}
    unobserve() {}
    disconnect() { disconnects += 1; }
  };
  const Q = loadQueue();
  const videos = [];
  for (let n = 1; n <= 3; n += 1) {
    const video = Object.assign(element(), { preload: '', load() {} });
    videos.push(video);
    Q.loadVideo(video, id(n), video, '', { onExpired() {}, onFailed() {} });
  }
  const watchingBefore = Q.debugCounts().nearWatchers;
  videos[0].isConnected = false;
  videos[1].isConnected = false;
  removeNodes();
  return { watchingBefore, watchingAfter: Q.debugCounts().nearWatchers, disconnects };
}

// The letterbox backdrop follows its photo: the photo's own blob URL on load, no second fetch, no URL
// before the photo has one, and the URL revoked only once both have left.
async function mirrorPhotoScenario() {
  const Q = loadQueue();
  let fetches = 0;
  global.fetch = async () => { fetches += 1; await new Promise((r) => setTimeout(r, 30)); return response(200); };
  const img = element();
  const backdrop = element();
  Q.loadPhoto(img, id(8), img, { onExpired() {} });
  Q.mirrorPhoto(img, backdrop);
  const beforeLoad = backdrop.src;
  await settle(() => img.src.indexOf('blob:') === 0, 5000);
  img.handlers.load();   // the browser's load event for the photo
  const afterLoad = { same: backdrop.src === img.src, blob: backdrop.src.indexOf('blob:') === 0 };
  // A second backdrop attached after the photo already loaded copies at once.
  const late = element();
  Object.assign(img, { complete: true, naturalWidth: 10 });
  Q.mirrorPhoto(img, late);
  img.isConnected = false;
  backdrop.isConnected = false;
  late.isConnected = false;
  removeNodes();
  return { beforeLoad, afterLoad, lateSame: late.src === img.src, fetches, revokedAfterBothLeft: !liveUrls.has(img.src) };
}

const scenarios = { mirrorPhoto: mirrorPhotoScenario, queue: queueScenario, handoff: handOffScenario, quote: quoteScenario,
  sharedBlob: sharedBlobScenario, unauthorized: unauthorizedScenario, awaitSend: awaitSendScenario,
  slowLink: slowLinkScenario, nearWatcher: nearWatcherScenario };
scenarios[scenario]().then((result) => { console.log(JSON.stringify(result)); process.exit(0); },
  (error) => { console.log(JSON.stringify({ error: String(error && error.stack || error) })); process.exit(1); });
