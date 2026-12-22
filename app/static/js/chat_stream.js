/*
 * Chat connection: tail load, SSE follow, catch-up, watchdog (contract §11).
 *
 * The server log is the source of truth; this module only guarantees every
 * event reaches the coordinator exactly once and in seq order.
 *
 * - open:     GET /api/chat/events?tail=300, then SSE /api/chat/stream?after=<lastSeq>.
 * - hidden:   close SSE (visibilitychange hidden, pagehide).
 * - visible:  wait 750 ms, GET events?after=<lastSeq> (loop while has_more), reopen SSE.
 * - silence:  no hb / event for 35 s -> drop the stream and catch up.
 * - any SSE error: close it ourselves, catch up over plain GET (which surfaces
 *   401/404 as real statuses, which EventSource cannot), then reopen with backoff.
 * - dedupe:   anything with seq <= lastSeq is dropped.
 *
 * Callbacks: onEvents(events, {initial}), onConnection(state), onFatal(kind)
 * where state is 'connecting' | 'live' | 'offline' and kind is 'locked' | 'unavailable'.
 */
(function () {
  'use strict';

  const TAIL_COUNT = 300;
  const CATCHUP_PAGE = 500;
  const RESUME_DELAY_MS = 750;
  const SILENCE_LIMIT_MS = 35000;
  const WATCHDOG_TICK_MS = 5000;
  const BACKOFF_STEPS_MS = [1000, 2000, 4000, 8000, 15000, 30000];
  // A stream that stayed up this long resets the backoff (the 5-minute server cap is routine).
  const HEALTHY_STREAM_MS = 10000;

  function create(callbacks) {
    let lastSeq = null;
    let source = null;
    let sourceOpenedAt = 0;
    let lastActivity = 0;
    let running = false;
    let busy = false;        // a catch-up is in flight
    let failures = 0;
    let timers = { resume: null, reconnect: null, watchdog: null };

    function fatalKindForStatus(status) {
      if (status === 401) return 'locked';
      if (status === 404) return 'unavailable';
      return null;
    }

    async function getJson(path) {
      const response = await fetch(path, { credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok) {
        const err = new Error('chat GET failed');
        err.status = response.status;
        throw err;
      }
      return response.json();
    }

    function deliver(events, options) {
      const fresh = [];
      (events || []).forEach(function (event) {
        if (!event || typeof event.seq !== 'number') return;
        if (lastSeq !== null && event.seq <= lastSeq) return;
        lastSeq = event.seq;
        fresh.push(event);
      });
      if (fresh.length || (options && options.initial)) callbacks.onEvents(fresh, options || {});
    }

    async function loadTail() {
      const data = await getJson('/api/chat/events?tail=' + TAIL_COUNT);
      deliver(data.events, { initial: true });
      if (typeof data.last_seq === 'number' && (lastSeq === null || data.last_seq > lastSeq)) {
        lastSeq = data.last_seq;
      }
      if (lastSeq === null) lastSeq = 0;
    }

    async function catchUp() {
      let hasMore = true;
      while (hasMore && running) {
        const data = await getJson('/api/chat/events?after=' + lastSeq + '&limit=' + CATCHUP_PAGE);
        deliver(data.events, {});
        hasMore = !!data.has_more && (data.events || []).length > 0;
      }
    }

    function closeSource() {
      if (source) {
        source.close();
        source = null;
      }
    }

    function openSource() {
      closeSource();
      if (!running || document.visibilityState === 'hidden') return;
      const stream = new EventSource('/api/chat/stream?after=' + lastSeq);
      source = stream;
      sourceOpenedAt = Date.now();
      lastActivity = Date.now();
      stream.addEventListener('hello', function () {
        lastActivity = Date.now();
        callbacks.onConnection('live');
      });
      stream.addEventListener('hb', function () { lastActivity = Date.now(); });
      stream.addEventListener('chat', function (message) {
        lastActivity = Date.now();
        let event;
        try { event = JSON.parse(message.data); } catch (_) { return; }
        deliver([event], {});
      });
      stream.onerror = function () {
        if (source !== stream) return;
        const wasHealthy = Date.now() - sourceOpenedAt > HEALTHY_STREAM_MS;
        closeSource();
        if (wasHealthy) failures = 0;
        scheduleReconnect();
      };
    }

    function scheduleReconnect() {
      if (!running || timers.reconnect) return;
      const delay = failures === 0 ? 0 : BACKOFF_STEPS_MS[Math.min(failures - 1, BACKOFF_STEPS_MS.length - 1)];
      if (failures > 0) callbacks.onConnection('offline');
      timers.reconnect = window.setTimeout(function () {
        timers.reconnect = null;
        resync();
      }, delay);
    }

    // Catch up over GET, then (re)open the stream. Serialized: SSE is closed meanwhile.
    async function resync() {
      if (!running || busy || document.visibilityState === 'hidden') return;
      busy = true;
      closeSource();
      callbacks.onConnection('connecting');
      try {
        if (lastSeq === null) await loadTail(); else await catchUp();
        busy = false;
        openSource();
      } catch (err) {
        busy = false;
        const fatal = fatalKindForStatus(err.status);
        if (fatal) {
          stop();
          callbacks.onFatal(fatal);
          return;
        }
        failures += 1;
        scheduleReconnect();
      }
    }

    function watchdog() {
      if (!running || busy || !source) return;
      if (Date.now() - lastActivity > SILENCE_LIMIT_MS) {
        closeSource();
        scheduleReconnect();
      }
    }

    function onHidden() {
      window.clearTimeout(timers.resume);
      timers.resume = null;
      closeSource();
    }

    function onShown() {
      if (!running) return;
      window.clearTimeout(timers.resume);
      timers.resume = window.setTimeout(function () {
        timers.resume = null;
        failures = 0;
        resync();
      }, RESUME_DELAY_MS);
    }

    function onVisibilityChange() {
      if (document.visibilityState === 'hidden') onHidden(); else onShown();
    }

    function onOnline() { failures = 0; window.clearTimeout(timers.reconnect); timers.reconnect = null; resync(); }

    function start() {
      if (running) return;
      running = true;
      failures = 0;
      document.addEventListener('visibilitychange', onVisibilityChange);
      window.addEventListener('pagehide', onHidden);
      window.addEventListener('pageshow', onShown);
      window.addEventListener('online', onOnline);
      timers.watchdog = window.setInterval(watchdog, WATCHDOG_TICK_MS);
      resync();
    }

    function stop() {
      running = false;
      closeSource();
      Object.keys(timers).forEach(function (key) {
        window.clearTimeout(timers[key]);
        window.clearInterval(timers[key]);
        timers[key] = null;
      });
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.removeEventListener('pagehide', onHidden);
      window.removeEventListener('pageshow', onShown);
      window.removeEventListener('online', onOnline);
    }

    return {
      start, stop,
      // Re-enter after leaving the tab keeps lastSeq, so only the gap is fetched.
      isRunning: function () { return running; },
      lastSeq: function () { return lastSeq; },
    };
  }

  window.MineruChatStream = { create };
})();
