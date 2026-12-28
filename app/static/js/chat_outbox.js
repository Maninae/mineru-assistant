/*
 * Chat outbox: POSTs that must eventually land, keyed by client_msg_id.
 *
 * - send() retries with backoff on network errors, 5xx (incl. 503 "chat busy" with
 *   Retry-After) and 429 until it gets a 200. Only that 200 settles an entry: the
 *   user_msg echo does not (the log append can succeed while the spool write fails).
 *   The server dedupes on client_msg_id, so a retry after a lost response is safe.
 * - A 4xx other than 401/404/429 is a permanent rejection: no auto-retry.
 * - After MAX_AUTO_ATTEMPTS, or once the message is AUTO_RETRY_MAX_AGE_MS old
 *   (counted from `options.firstSentAt`, default now), the entry is marked failed
 *   and waits for an explicit tap (the bubble's "Retry", one attempt). Coming back
 *   online retries failed entries only while they are under that age (contract 16).
 *   The age is checked again when a backoff timer fires (a timer can fire hours late
 *   after the device slept).
 * - 401 / 404 are reported to onFatal and stop the entry (no retry storm).
 * - 423 (session locked) drops the entry and reports 'locked': the caller turns
 *   the text back into a draft. It is never resent automatically.
 *
 * - No Background Sync and no POSTs from the service worker: only this page sends.
 *
 * Callbacks: onState(clientMsgId, 'pending' | 'sent' | 'failed' | 'locked', entry), onFatal(kind).
 */
(function () {
  'use strict';

  const BACKOFF_STEPS_MS = [1000, 2000, 4000, 8000, 15000, 30000];
  const MAX_AUTO_ATTEMPTS = 6;
  const AUTO_RETRY_MAX_AGE_MS = 2 * 60 * 1000;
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

    // One sender per id across windows (Web Locks, where available): two tabs never retry the same message at once.
    function postOnce(entry) {
      if (navigator.locks && typeof navigator.locks.request === 'function') {
        return navigator.locks.request('mineru-chat-outbox:' + entry.id, function () { return postJson(entry.path, entry.body); });
      }
      return postJson(entry.path, entry.body);
    }

    async function attempt(entry) {
      entry.timer = null;
      entry.attempts += 1;
      const result = await postOnce(entry);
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
      if (!transient || entry.attempts >= MAX_AUTO_ATTEMPTS || !mayAutoRetry(entry)) {
        setState(entry, 'failed');
        return;
      }
      const backoff = BACKOFF_STEPS_MS[Math.min(entry.attempts - 1, BACKOFF_STEPS_MS.length - 1)];
      entry.timer = window.setTimeout(function () {
        // Re-checked when the timer fires: a device that slept past the 2 minutes must not send on wake.
        if (!mayAutoRetry(entry)) { entry.timer = null; setState(entry, 'failed'); return; }
        attempt(entry);
      }, Math.max(backoff, result.retryAfterMs));
    }

    function mayAutoRetry(entry) {
      return Date.now() - entry.firstSentAt < AUTO_RETRY_MAX_AGE_MS;
    }

    // options.firstSentAt (ms): when the owner first sent this message; an old one gets one attempt.
    function send(path, body, options) {
      const id = body.client_msg_id;
      const firstSentAt = options && options.firstSentAt ? options.firstSentAt : Date.now();
      const entry = { id: id, path: path, body: body, attempts: 0, timer: null, state: 'pending', firstSentAt: firstSentAt };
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

    function retryAllFailed() {
      entries.forEach(function (entry) { if (entry.state === 'failed' && mayAutoRetry(entry)) retry(entry.id); });
    }

    window.addEventListener('online', retryAllFailed);

    function inFlight() {
      let busy = false;
      entries.forEach(function (entry) { if (entry.state === 'pending') busy = true; });
      return busy;
    }

    return { send, retry, inFlight, has: function (id) { return entries.has(id); }, AUTO_RETRY_MAX_AGE_MS };
  }

  window.MineruChatOutbox = { create, newClientMsgId, postJson };
})();
