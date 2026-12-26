/*
 * Sends that have not been confirmed yet, kept across reloads (contract #19, delivery state; #22).
 *
 * One record per message, written BEFORE its POST and deleted on the POST's 200 or once
 * a `user_msg` carrying its id shows up in history or the stream:
 *   {client_msg_id, text, attachment_ids, created_at}
 *
 * - After a reload a record whose id is not in history is shown as "Not sent · Retry"
 *   and resent ONLY on a tap, with its original id (never automatically: a doubled
 *   message is acted on twice by the session).
 * - Same `mineru-chat` IndexedDB as chat_cache.js (store `pending`), same rule: only
 *   while the server reports the passphrase gate `off`; every call fails soft.
 * - Never holds a passphrase (pause/unlock/Stop never go through here).
 */
(function () {
  'use strict';

  const CLIENT_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;
  const MAX_TEXT_CHARS = 8000;
  let enabled = false;

  function setEnabled(value) { enabled = !!value; }

  function isValidRecord(record) {
    return !!record && typeof record === 'object'
      && typeof record.client_msg_id === 'string' && CLIENT_ID_PATTERN.test(record.client_msg_id)
      && typeof record.text === 'string' && record.text.length <= MAX_TEXT_CHARS
      && Number.isFinite(record.created_at)
      && (record.attachment_ids === null || (Array.isArray(record.attachment_ids)
        && record.attachment_ids.every(function (id) { return typeof id === 'string' && /^[0-9a-f]{24}$/.test(id); })));
  }

  async function withStore(mode, work) {
    if (!enabled) return null;
    try {
      const db = await window.MineruChatCache.openDb();
      if (!db) return null;
      const tx = db.transaction('pending', mode);
      const result = work(tx.objectStore('pending'));
      await new Promise(function (resolve, reject) {
        tx.oncomplete = resolve;
        tx.onerror = function () { reject(tx.error); };
        tx.onabort = function () { reject(tx.error); };
      });
      return result;
    } catch (_) {
      return null;
    }
  }

  function put(clientMsgId, text, attachmentIds) {
    const record = {
      client_msg_id: clientMsgId, text: text,
      attachment_ids: attachmentIds && attachmentIds.length ? attachmentIds.slice() : null,
      created_at: Date.now(),
    };
    if (!isValidRecord(record)) return Promise.resolve(null);
    return withStore('readwrite', function (store) { store.put(record); });
  }

  function remove(clientMsgId) {
    return withStore('readwrite', function (store) { store.delete(clientMsgId); });
  }

  async function list() {
    const holder = {};
    await withStore('readonly', function (store) {
      const req = store.getAll();
      req.onsuccess = function () { holder.records = req.result; };
    });
    return (holder.records || []).filter(isValidRecord).sort(function (a, b) { return a.created_at - b.created_at; });
  }

  window.MineruChatPendingStore = { setEnabled, put, remove, list, isValidRecord };
})();
