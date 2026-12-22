/*
 * Chat outbox: POSTs that must eventually land, keyed by client_msg_id.
 *
 * - send() retries with backoff on network errors, 5xx and 429 until it gets
 *   a 200; the server dedupes on client_msg_id, so a retry after a lost
 *   response is safe (it answers `duplicate: true` with the same seq).
 * - A 4xx other than 401/404/429 is a permanent rejection: no auto-retry.
 * - After MAX_AUTO_ATTEMPTS the entry is marked failed and waits for a manual
 *   retry (the bubble's "Retry"); coming back online retries failed entries too.
 * - 401 / 404 are reported to onFatal and stop the entry (no retry storm).
 * - 423 (session locked) drops the entry and reports 'locked': the caller turns
 *   the text back into a draft. It is never resent automatically.
 *
 * Callbacks: onState(clientMsgId, 'pending' | 'sent' | 'failed' | 'locked', entry), onFatal(kind).
 */
(function () {
  'use strict';

  const BACKOFF_STEPS_MS = [1000, 2000, 4000, 8000, 15000, 30000];
  const MAX_AUTO_ATTEMPTS = 6;
  const REQUEST_TIMEOUT_MS = 15000;
  const CLIENT_ID_BYTES = 16; // 16 random bytes -> 22 base64url chars

  function newClientMsgId() {
    const bytes = new Uint8Array(CLIENT_ID_BYTES);
    crypto.getRandomValues(bytes);
    let binary = '';
    bytes.forEach(function (b) { binary += String.fromCharCode(b); });
    return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  async function postJson(path, body) {
    const controller = new AbortController();
    const timer = window.setTimeout(function () { controller.abort(); }, REQUEST_TIMEOUT_MS);
    try {
      const response = await fetch(path, {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      let data = null;
      try { data = await response.json(); } catch (_) { data = null; }
      const retryAfter = Number(response.headers.get('Retry-After')) || 0;
      return { status: response.status, data: data, retryAfterMs: retryAfter * 1000 };
    } catch (_) {
      return { status: 0, data: null, retryAfterMs: 0 };
    } finally {
      window.clearTimeout(timer);
    }
  }

  function create(callbacks) {
    const entries = new Map(); // clientMsgId -> {path, body, attempts, timer, state}

    function setState(entry, state) {
      entry.state = state;
      callbacks.onState(entry.id, state, entry);
    }

    async function attempt(entry) {
      entry.timer = null;
      entry.attempts += 1;
      const result = await postJson(entry.path, entry.body);
      if (!entries.has(entry.id)) return; // resolved by the echo meanwhile
      if (result.status === 200) {
        entries.delete(entry.id);
        entry.result = result.data;
        setState(entry, 'sent');
        return;
      }
      if (result.status === 423) {
        entries.delete(entry.id);
        setState(entry, 'locked');
        return;
      }
      if (result.status === 401 || result.status === 404) {
        setState(entry, 'failed');
        callbacks.onFatal(result.status === 401 ? 'locked' : 'unavailable');
        return;
      }
      const transient = result.status === 0 || result.status === 429 || result.status >= 500;
      if (!transient || entry.attempts >= MAX_AUTO_ATTEMPTS) {
        setState(entry, 'failed');
        return;
      }
      const backoff = BACKOFF_STEPS_MS[Math.min(entry.attempts - 1, BACKOFF_STEPS_MS.length - 1)];
      entry.timer = window.setTimeout(function () { attempt(entry); }, Math.max(backoff, result.retryAfterMs));
    }

    function send(path, body) {
      const id = body.client_msg_id;
      const entry = { id: id, path: path, body: body, attempts: 0, timer: null, state: 'pending' };
      entries.set(id, entry);
      setState(entry, 'pending');
      attempt(entry);
      return entry;
    }

    function retry(id) {
      const entry = entries.get(id);
      if (!entry || entry.state !== 'failed') return;
      entry.attempts = 0;
      setState(entry, 'pending');
      attempt(entry);
    }

    // The user_msg echo proves the server has it: stop retrying.
    function resolve(id) {
      const entry = entries.get(id);
      if (!entry) return;
      window.clearTimeout(entry.timer);
      entries.delete(id);
    }

    function retryAllFailed() {
      entries.forEach(function (entry) { if (entry.state === 'failed') retry(entry.id); });
    }

    window.addEventListener('online', retryAllFailed);

    return { send, retry, resolve, has: function (id) { return entries.has(id); } };
  }

  window.MineruChatOutbox = { create, newClientMsgId, postJson };
})();
