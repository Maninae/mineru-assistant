/*
 * Chat boot from the on-device cache (contract #22): paint cached history before the network answers.
 *
 * chat.js owns the state; this module draws into it and forgets what it drew:
 *   - boot():            ONE shared promise per page. It reads the cache (chat_cache.js started the
 *                        read when it loaded), renders the newest FIRST_PAINT_EVENTS at once and the
 *                        rest in idle chunks, seeds the stream's cursor and the composer's lock state.
 *                        Older chunks are drawn AFTER newer events, so they must not touch live state:
 *                        their delivery markers and acks are applied in log order before the first
 *                        paint (applyDeliveryState), and their turns go to a throwaway table whose
 *                        step groups are settled (an ended turn never comes back as running).
 *                        Every enter() awaits the same promise before starting the stream, so a quick
 *                        leave / re-enter can never draw the cached rows on top of a live tail.
 *   - logReset():        the server's log is not the cached one: cache, rows and owner state go.
 *   - forgetEverything(): the server turned chat off or locked it: cache (pending sends included)
 *                        and every rendered row go, so nothing cached stays on screen.
 *   - restorePendingRows(): sends a reload left unconfirmed come back as "Not sent · Retry".
 *   - [origin hook] history paging (chat_history.js): the rendered cached events are its live tail
 *                        (noteLive, initial), since a seeded stream's first batch is never `initial`.
 *                        state.olderChunksPending holds paging until the idle chunks are drawn (older
 *                        cached rows go in at the top of the log; history rows must land above them).
 *                        Only the rendered slice is noted, so cached events not drawn are paged in, not skipped.
 *
 * ctx: {state, node(id), applyAll(events), applyDeliveryState(events), setLocked(locked, options),
 *       refreshTurnUi(), createOwnerRows()}
 */
(function () {
  'use strict';

  const Cache = () => window.MineruChatCache;
  const Marks = () => window.MineruChatAckMarks;
  const Pending = () => window.MineruChatPendingStore;
  // Cached rows drawn before the first paint; older ones follow in idle chunks.
  const FIRST_PAINT_EVENTS = 80;
  const IDLE_CHUNK_EVENTS = 60;
  const MAX_CACHED_RENDER_EVENTS = 300;

  function whenIdle(callback) {
    if ('requestIdleCallback' in window) window.requestIdleCallback(callback, { timeout: 500 });
    else window.setTimeout(callback, 50);
  }

  function create(ctx) {
    const state = ctx.state;
    const $ = ctx.node;
    let bootPromise = null;

    function emptyLast() { return { dayKey: null, side: null, ts: 0, row: null }; }

    // Sends a reload left unconfirmed come back as "Not sent · Retry" rows; keep the newest in view.
    function restorePendingRows(records) {
      if (!records.length) return;
      const wasNearBottom = state.viewport.isNearBottom();
      state.owner.restorePending(records);
      if (wasNearBottom) state.viewport.pinToBottom();
    }

    // Older cached events go into a fragment, then above what is on screen without moving it.
    // Rows only: markers and acks were applied before the first paint, turns land in a throwaway table.
    function renderOlderChunk(older) {
      const fragment = document.createDocumentFragment();
      const savedLast = state.last;
      const savedAppended = state.lastAppended;
      const liveTurns = state.turns;
      const olderTurns = new Map();
      const liveMirrored = state.mirroredStatus;
      state.logTarget = fragment;
      state.last = emptyLast();
      state.lastAppended = null;   // an older step line never joins a newer row's group
      state.turns = olderTurns;
      state.mirroredStatus = new Map();   // [origin hook] older mirrored step groups never take newer lines
      state.replaying = true;
      state.olderReplay = true;
      state.initialBatch = true;   // lock events in old history never move the mode
      try {
        ctx.applyAll(older);
      } finally {
        state.initialBatch = false;
        state.initialBatchLock = null;
        state.olderReplay = false;
        state.replaying = false;
        state.turns = liveTurns;
        state.mirroredStatus = liveMirrored;
      }
      // Whatever older turns are still "running", the newer part (and the live stream) owns the truth.
      olderTurns.forEach(function (turn) {
        if (turn.statusEl) window.MineruChatRender.setStatusLive(turn.statusEl, false);
      });
      const olderDay = state.last.dayKey;
      state.logTarget = null;
      state.last = savedLast;
      state.lastAppended = savedAppended;
      const log = $('chat-log');
      const firstNewer = log.firstChild;
      // The newer part opened with its own day separator: drop it when the older part ends on that day.
      if (firstNewer && firstNewer.classList && firstNewer.classList.contains('chat-day') && olderDay !== null
          && firstNewer.dataset.dayKey === olderDay) {
        firstNewer.remove();
      }
      const scroller = $('chat-scroll');
      const fromBottom = scroller.scrollHeight - scroller.scrollTop;
      let boundary = log.firstElementChild;
      while (boundary && !boundary.classList.contains('chat-row')) boundary = boundary.nextElementSibling;
      log.insertBefore(fragment, log.firstChild);
      // [origin hook] the newer part's first bubble may now continue a mirrored turn: its label follows.
      if (boundary && boundary.dataset.origin === 'telegram' && boundary.dataset.side === 'assistant') {
        window.MineruChatOriginRows.refreshAssistantLabel(boundary);
      }
      scroller.scrollTop = scroller.scrollHeight - fromBottom;   // keep what is on screen still
    }

    // Draw the cached history, newest part first, then seed the stream and the composer from it.
    function renderCached(cached) {
      const events = cached.events.slice(-MAX_CACHED_RENDER_EVENTS);
      state.gate = 'off';
      state.cacheEnabled = true;
      Pending().setEnabled(true);
      if (cached.meta.feeds && window.MineruChatLinks && window.MineruChatLinks.seedFeedDirs) {
        window.MineruChatLinks.seedFeedDirs(cached.meta.feeds);
      }
      const split = Math.max(0, events.length - FIRST_PAINT_EVENTS);
      state.replaying = true;
      state.initialBatch = true;
      // The older part's markers and acks first, in log order, so the newer part's always win.
      ctx.applyDeliveryState(events.slice(0, split));
      ctx.applyAll(events.slice(split));
      state.initialBatch = false;   // history locks are ignored here: the cached `lock` is the state
      state.initialBatchLock = null;
      state.replaying = false;
      ctx.setLocked(cached.meta.lock !== 'unlocked', { provisional: true });
      state.stream.seed(cached.meta.lastSeq, cached.meta.logId);
      $('chat-empty').hidden = $('chat-log').childElementCount > 0;
      state.viewport.pinToBottom();
      ctx.refreshTurnUi();
      try { performance.mark('chat-cache-rendered'); } catch (_) { /* old browsers */ }
      Pending().list().then(restorePendingRows);
      let older = events.slice(0, split);
      const generation = state.renderGeneration;
      state.olderChunksPending = older.length > 0;
      if (state.history) state.history.noteLive(events, true);   // [origin hook] the drawn cache is the tail
      function nextChunk() {
        if (!older.length || generation !== state.renderGeneration) return;
        const chunk = older.slice(-IDLE_CHUNK_EVENTS);
        older = older.slice(0, -IDLE_CHUNK_EVENTS);
        try {
          renderOlderChunk(chunk);
        } catch (_) {
          older = [];   // a broken chunk ends the older replay; paging still starts
        }
        if (older.length) { whenIdle(nextChunk); return; }
        state.olderChunksPending = false;
        if (state.history) state.history.check();   // [origin hook] paging may start now
      }
      if (older.length) whenIdle(nextChunk);
    }

    // Rows, turns and owner state drawn so far go; idle chunks of the old render stop.
    function clearRendered() {
      state.renderGeneration += 1;
      state.olderChunksPending = false;
      $('chat-log').innerHTML = '';
      state.turns.clear();
      state.mirroredStatus.clear();
      if (state.history) state.history.reset();   // [origin hook] history rows and cursor start over
      state.last = emptyLast();
      state.lastAppended = null;
      Marks().reset();
      state.owner = ctx.createOwnerRows();
      state.owner.attachOutbox(state.outbox);
    }

    // The server's log is not the one the cache came from (the pending store stays: its sends are judged later).
    function logReset() {
      Cache().wipe(false);
      clearRendered();
    }

    // Chat is off or locked on the server now: nothing cached stays on the device or on screen.
    // Rows go at once; the returned promise settles when the store is empty (await it before navigating).
    function forgetEverything() {
      state.cacheEnabled = false;
      Pending().setEnabled(false);
      clearRendered();
      $('chat-pending').innerHTML = '';
      return Cache().wipe(true);
    }

    function boot() {
      if (!bootPromise) {
        bootPromise = (async function () {
          let cached = null;
          try { cached = await Cache().initialRead(); } catch (_) { cached = null; }
          if (!cached || !cached.events.length || state.fatal) return;
          try { renderCached(cached); } catch (_) { logReset(); }
        })();
      }
      return bootPromise;
    }

    return { boot, logReset, forgetEverything, restorePendingRows };
  }

  window.MineruChatBoot = { create };
})();
