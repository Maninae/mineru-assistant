/*
 * Chat connection: tail load, SSE follow, catch-up, watchdog (contract §11).
 *
 * The server log is the source of truth; this module only guarantees every
 * event reaches the coordinator exactly once and in seq order.
 *
 * - open:     GET /api/chat/events?tail=300, then SSE /api/chat/stream?after=<lastSeq>.
 *             With the on-device cache seeded (seed()), GET events?after=<cached lastSeq>
 *             instead; a different `log_id` (the log was replaced or rewritten) or a
 *             server `head_seq` behind the cache calls onLogReset() and falls back to the tail.
 * - hidden:   close SSE (visibilitychange hidden, pagehide).
 * - visible:  wait 750 ms, GET events?after=<lastSeq> (loop while has_more), reopen SSE.
 *             `pageshow` counts only when the page came back from the back/forward cache
 *             (event.persisted): it also fires on a normal load, which must not reopen a healthy stream.
 * - silence:  no hb / event for 35 s -> drop the stream and catch up.
 * - any SSE error: close it ourselves, catch up over plain GET (which surfaces
 *   401/404 as real statuses, which EventSource cannot), then reopen with backoff.
 * - dedupe:   anything with seq <= lastSeq is dropped.
 * - cursor:   lastSeq advances only from events actually received; the server's
 *             last_seq is used only for an empty tail (contract §13 B).
 * - backoff:  a stream that errors before `hello` or dies within HEALTHY_STREAM_MS
 *             (503 when every slot is taken, 4xx/5xx) counts as a failure;
 *             exponential, capped at 30 s; only a healthy stream resets it.
 *
 * Callbacks: onEvents(events, {initial, catchUp}), onConnection(state), onFatal(kind),
 * onLock('locked' | 'unlocked') from the `lock` field of events responses and hello,
 * onServerInfo({gate, logId}) from each events response, onLogReset() before a cache is discarded.
 * where state is 'connecting' | 'live' | 'offline' and kind is 'locked' | 'unavailable'.
 */
(function () {
  'use strict';

  const TAIL_COUNT = 300;
  const CATCHUP_PAGE = 500;
  const RESUME_DELAY_MS = 750;
  const SILENCE_LIMIT_MS = 35000;
  const WATCHDOG_TICK_MS = 5000;
  const BACKOFF_STEPS_MS = [1000, 2000, 4000, 8000, 16000, 30000];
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
    let seededLogId = null;  // log_id the cached history belongs to (null: no cache in use)
    let seededLastSeq = null;
    let timers = { resume: null, reconnect: null, watchdog: null };

    function fatalKindForStatus(status) {
      if (status === 401) return 'locked';
      if (status === 404) return 'unavailable';
      return null;
    }

    async function getJson(path) {
      const response = await fetch(path, { credentials: 'same-origin', cache: 'no-store' });
      if (window.MineruSwUpdate) window.MineruSwUpdate.noteServerBuild(response.headers.get('X-App-Build'));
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

    // A successful response that carries `lock` is a report: null (nothing published yet) or any
    // unknown value counts as locked, as the server does (it answers 423 to a send).
    function reportLock(data) {
      if (!data || typeof data !== 'object' || !('lock' in data)) return;
      callbacks.onLock(data.lock === 'unlocked' ? 'unlocked' : 'locked', { unknown: data.lock !== 'locked' && data.lock !== 'unlocked' });
    }

    // Events responses carry `gate` and `log_id` (contract #22).
    function reportServerInfo(data) {
      if (!data || typeof data !== 'object' || !callbacks.onServerInfo) return;
      callbacks.onServerInfo({
        gate: data.gate === 'off' ? 'off' : (data.gate === 'on' ? 'on' : null),
        logId: typeof data.log_id === 'string' ? data.log_id : null,
      });
    }

    // True when the cached history no longer matches the server's log.
    function cacheIsStale(data) {
      if (seededLogId === null) return false;
      const logChanged = typeof data.log_id === 'string' && data.log_id !== seededLogId;
      // head_seq is the log's real highest seq (last_seq only echoes `after` when nothing is newer).
      const behind = typeof data.head_seq === 'number' && data.head_seq < seededLastSeq;
      return logChanged || behind;
    }

    async function loadTail() {
      const data = await getJson('/api/chat/events?tail=' + TAIL_COUNT);
      reportServerInfo(data);
      deliver(data.events, { initial: true });
      // Empty tail: start from the server's cursor (0 for an empty log), never past a real event.
      if (lastSeq === null) lastSeq = typeof data.last_seq === 'number' ? data.last_seq : 0;
      reportLock(data);
    }

    async function catchUp() {
      let hasMore = true;
      while (hasMore && running) {
        const data = await getJson('/api/chat/events?after=' + lastSeq + '&limit=' + CATCHUP_PAGE);
        if (cacheIsStale(data)) {
          seededLogId = null;
          lastSeq = null;
          if (callbacks.onLogReset) callbacks.onLogReset();
          await loadTail();
          return;
        }
        seededLogId = null;   // verified once: the live log is the cached one
        reportServerInfo(data);
        deliver(data.events, { catchUp: true });   // rows missed while away: drawn as history
        reportLock(data);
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
      let helloSeen = false;
      source = stream;
      sourceOpenedAt = Date.now();
      lastActivity = Date.now();
      stream.addEventListener('hello', function (message) {
        helloSeen = true;
        lastActivity = Date.now();
        callbacks.onConnection('live');
        try { reportLock(JSON.parse(message.data)); } catch (_) { /* hello without JSON */ }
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
        const wasHealthy = helloSeen && Date.now() - sourceOpenedAt >= HEALTHY_STREAM_MS;
        closeSource();
        failures = wasHealthy ? 0 : failures + 1;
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

    function onPageShow(event) {
      if (event && event.persisted) onShown();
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
      window.addEventListener('pageshow', onPageShow);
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
      window.removeEventListener('pageshow', onPageShow);
      window.removeEventListener('online', onOnline);
    }

    // Cached history is already rendered up to `cachedLastSeq`: the first sync fetches only what is newer.
    function seed(cachedLastSeq, logId) {
      if (lastSeq !== null || running) return;
      lastSeq = cachedLastSeq;
      seededLastSeq = cachedLastSeq;
      seededLogId = logId;
    }

    return {
      start, stop, seed,
      // Re-enter after leaving the tab keeps lastSeq, so only the gap is fetched.
      isRunning: function () { return running; },
      lastSeq: function () { return lastSeq; },
    };
  }

  window.MineruChatStream = { create };
})();
