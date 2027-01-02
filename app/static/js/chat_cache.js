/*
 * On-device chat history (contract #22): plain IndexedDB, so an open paints the chat
 * before the network answers.
 *
 * Database `mineru-chat` v1:
 *   events  key seq              raw event JSON exactly as the server delivered it
 *   meta    key name             lastSeq, lock, logId, gate, feeds
 *   pending key client_msg_id    sends not yet confirmed (chat_pending_store.js)
 *
 * - Raw events only, never rendered HTML: cached events go through the same render
 *   code as live ones (DOMPurify included), so a bad entry is no worse than a bad
 *   server event. Each one is validated on read; anything off-shape is dropped.
 * - Newest MAX_EVENTS kept, pruned in the write's own transaction.
 * - Never stored: media bytes, passphrases (daemon or web), drafts, push endpoints,
 *   anything from /secret. A message marked `meta.sensitive` (a /secret link) is stored
 *   with PRIVATE_BODY in place of its text, so its row stays and its text does not.
 * - Used only when the server says the passphrase gate is `off`; with it on
 *   (another operator's choice to lock the app) the store is wiped, never written.
 * - Every call fails soft (private mode, quota, a blocked upgrade): the app then
 *   behaves as if nothing were cached.
 *
 * The read starts when this file runs, so it is usually done before app.js boots.
 */
(function () {
  'use strict';

  const DB_NAME = 'mineru-chat';
  const DB_VERSION = 1;
  const MAX_EVENTS = 500;
  const KNOWN_TYPES = new Set([
    'user_msg', 'bubble_final', 'notice', 'delivery', 'media',
    'turn_start', 'turn_end', 'status', 'typing', 'ack', 'bubble_delta',
  ]);
  const PRIVATE_BODY = '*Private message: not kept on this device. If it was a link, ask for a new one.*';
  const META_KEYS = ['lastSeq', 'lock', 'logId', 'gate', 'feeds'];

  let dbPromise = null;

  function request(req) {
    return new Promise(function (resolve, reject) {
      req.onsuccess = function () { resolve(req.result); };
      req.onerror = function () { reject(req.error); };
    });
  }

  function done(tx) {
    return new Promise(function (resolve, reject) {
      tx.oncomplete = function () { resolve(); };
      tx.onerror = function () { reject(tx.error); };
      tx.onabort = function () { reject(tx.error); };
    });
  }

  function openDb() {
    if (dbPromise) return dbPromise;
    dbPromise = new Promise(function (resolve) {
      if (!('indexedDB' in window)) { resolve(null); return; }
      let req;
      try { req = window.indexedDB.open(DB_NAME, DB_VERSION); } catch (_) { resolve(null); return; }
      req.onupgradeneeded = function () {
        const db = req.result;
        if (!db.objectStoreNames.contains('events')) db.createObjectStore('events', { keyPath: 'seq' });
        if (!db.objectStoreNames.contains('meta')) db.createObjectStore('meta');
        if (!db.objectStoreNames.contains('pending')) db.createObjectStore('pending', { keyPath: 'client_msg_id' });
      };
      req.onsuccess = function () {
        const db = req.result;
        db.onversionchange = function () { db.close(); };
        resolve(db);
      };
      req.onerror = function () { resolve(null); };
      req.onblocked = function () { resolve(null); };
    });
    return dbPromise;
  }

  function isPlainObject(value) {
    return !!value && typeof value === 'object' && !Array.isArray(value);
  }

  function isValidEvent(event) {
    if (!isPlainObject(event)) return false;
    if (!Number.isSafeInteger(event.seq) || event.seq < 1) return false;
    if (typeof event.type !== 'string' || !KNOWN_TYPES.has(event.type)) return false;
    if ('body' in event && event.body !== null && typeof event.body !== 'string') return false;
    if ('meta' in event && event.meta !== null && !isPlainObject(event.meta)) return false;
    if ('ts' in event && event.ts !== null && !Number.isFinite(event.ts)) return false;
    return true;
  }

  // The event as it may be stored on the phone.
  function deviceCopy(event) {
    if (!event.meta || !event.meta.sensitive || typeof event.body !== 'string') return event;
    return Object.assign({}, event, { body: PRIVATE_BODY });
  }

  // {events: [...] oldest first, meta: {...}} or null when nothing usable is stored.
  async function readAll() {
    try {
      const db = await openDb();
      if (!db) return null;
      const tx = db.transaction(['events', 'meta'], 'readonly');
      const eventsReq = request(tx.objectStore('events').getAll());
      const metaStore = tx.objectStore('meta');
      const metaReqs = META_KEYS.map(function (key) { return request(metaStore.get(key)); });
      const events = (await eventsReq).filter(isValidEvent).sort(function (a, b) { return a.seq - b.seq; });
      const values = await Promise.all(metaReqs);
      const meta = {};
      META_KEYS.forEach(function (key, index) { meta[key] = values[index]; });
      if (meta.gate !== 'off' || !Number.isSafeInteger(meta.lastSeq) || typeof meta.logId !== 'string') return null;
      return { events: events, meta: meta };
    } catch (_) {
      return null;
    }
  }

  // Append delivered events and update meta in one transaction; keep the newest MAX_EVENTS.
  async function putEvents(events, meta) {
    try {
      const db = await openDb();
      if (!db) return;
      const tx = db.transaction(['events', 'meta'], 'readwrite');
      const store = tx.objectStore('events');
      (events || []).forEach(function (event) { if (isValidEvent(event)) store.put(deviceCopy(event)); });
      const metaStore = tx.objectStore('meta');
      Object.keys(meta || {}).forEach(function (key) {
        if (META_KEYS.indexOf(key) >= 0 && meta[key] !== undefined) metaStore.put(meta[key], key);
      });
      const countReq = store.count();
      countReq.onsuccess = function () {
        let excess = countReq.result - MAX_EVENTS;
        if (excess <= 0) return;
        store.openKeyCursor().onsuccess = function (cursorEvent) {
          const cursor = cursorEvent.target.result;
          if (!cursor || excess <= 0) return;
          store.delete(cursor.primaryKey);
          excess -= 1;
          cursor.continue();
        };
      };
      await done(tx);
    } catch (_) { /* best effort */ }
  }

  async function setMeta(key, value) {
    if (META_KEYS.indexOf(key) < 0) return;
    try {
      const db = await openDb();
      if (!db) return;
      const tx = db.transaction('meta', 'readwrite');
      tx.objectStore('meta').put(value, key);
      await done(tx);
    } catch (_) { /* best effort */ }
  }

  // Forget the history and meta (the pending store is the outbox's: kept unless `everything`).
  async function wipe(everything) {
    try {
      const db = await openDb();
      if (!db) return;
      const names = everything ? ['events', 'meta', 'pending'] : ['events', 'meta'];
      const tx = db.transaction(names, 'readwrite');
      names.forEach(function (name) { tx.objectStore(name).clear(); });
      await done(tx);
    } catch (_) { /* best effort */ }
  }

  // Started now, so the boot render usually has it by the time the router enters the chat.
  const initialRead = readAll();

  window.MineruChatCache = {
    openDb, readAll, putEvents, setMeta, wipe, isValidEvent,
    initialRead: function () { return initialRead; },
    MAX_EVENTS,
  };
})();
