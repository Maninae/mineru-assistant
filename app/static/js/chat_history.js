/*
 * "Load older": pages older history into the top of the chat log from GET /api/chat/history
 * (mirror contract 5c and 6). chat.js owns the live tail; this module owns everything above it.
 *
 * - Trigger: #chat-scroll within NEAR_TOP_PX of its top (on scroll, after the tail loads, after
 *   each inserted page, so a short chat fills itself). One request in flight.
 * - Cursor: the first call sends before_seq = the smallest seq the client holds, ignoring
 *   events with meta.lock (compaction's copied lock event keeps its old seq), else the stream's
 *   last seq + 1; later calls echo the server's `next`. Stops when has_more is false.
 * - Dedupe: live items by seq (every seq the tail handed over counts as seen), imported by hid.
 * - Insert by time: each item goes before the first log row whose ts is greater (equal ts:
 *   before a row with a larger seq), then relayoutLog() rebuilds day separators, grouping
 *   and the "via Telegram" labels for the whole log.
 * - Scroll anchoring (#chat-scroll has `overflow-anchor: none`; iOS Safari has no scroll
 *   anchoring at all): the first visible row and its offset are taken before the DOM change
 *   and scrollTop is corrected synchronously after it, before paint.
 * - iOS momentum: WebKit ignores scrollTop writes during a momentum scroll (bug 187449), so a
 *   fetched page waits while a finger is down or scroll events are still arriving
 *   (SCROLL_IDLE_MS), then goes in with its correction in one task. Never fights a flick. A touch
 *   silent for TOUCH_STALE_MS counts as over (a lost touchend cannot hold a page forever).
 * - Edge row above the log (visibility owned here, never by CSS `:has()`): fixed height in every
 *   state (no shift when its text changes):
 *   blank while more may exist, "Loading earlier messages" while fetching, "Start of history"
 *   at the end; hidden only when history is unavailable (404/400) or the log has no rows.
 * - Errors: 429/503/5xx/network retry: Retry-After sets the pace (1-60 s, backoff not grown),
 *   else backoff 1, 2, 4 ... 30 s; 401 hands the
 *   page to the lock screen (deps.onFatal('locked')); 404/400 stop quietly. A request still open
 *   after FETCH_TIMEOUT_MS is aborted and retried. After MAX_CONSECUTIVE_FAILURES failures in a row
 *   the edge row reads "Couldn't load earlier messages · Retry" and nothing is asked until a tap.
 * - reset(): a full transcript reload (or the boot forgetting its rows) drops every history row and
 *   the cursor, and waits for the next tail. With no tail seq and no stream cursor nothing is asked.
 * - The client keeps no row cap, so history rows are never thrown away while the page lives.
 */
(function () {
  'use strict';

  const NEAR_TOP_PX = 600;
  const PAGE_LIMIT = 50;
  const SCROLL_IDLE_MS = 150;
  const TOUCH_STALE_MS = 5000;
  const FETCH_TIMEOUT_MS = 20000;
  const FLUSH_POLL_MS = 100;
  const BACKOFF_STEPS_MS = [1000, 2000, 4000, 8000, 16000, 30000];
  const RETRY_AFTER_MIN_MS = 1000;
  const MAX_CONSECUTIVE_FAILURES = 30;   // then a quiet Retry row instead of asking forever
  const RETRY_AFTER_MAX_MS = 60000;
  const GROUP_WINDOW_SECONDS = 120;
  const HID_PATTERN = /^[0-9a-f]{24}$/;
  const MAX_SEQ = 9007199254740992;   // 2^53, the route's bound
  const EDGE_TEXT = {
    more: '',
    loading: 'Loading earlier messages\u2026',
    retrying: 'Couldn\u2019t load earlier messages. Retrying\u2026',
    paused: 'Couldn\u2019t load earlier messages \u00B7 ',
    end: 'Start of history',
  };

  function finite(value) { return typeof value === 'number' && isFinite(value); }

  function rowTs(node) { return Number(node.dataset.ts); }

  function isRowNode(node) { return !!node && !node.classList.contains('chat-day'); }

  // Day separators, grouping and mirrored-turn labels for the whole log, from each row's dataset.
  function relayoutLog(log) {
    const R = window.MineruChatRender;
    Array.prototype.slice.call(log.querySelectorAll(':scope > .chat-day')).forEach(function (sep) { sep.remove(); });
    let dayKey = null;
    Array.prototype.slice.call(log.children).forEach(function (node) {
      const ts = finite(rowTs(node)) ? rowTs(node) : Date.now() / 1000;
      const key = R.dayKey(ts);
      if (key !== dayKey) {
        log.insertBefore(R.buildDaySeparator(ts), node);
        dayKey = key;
      }
    });
    const nodes = log.children;
    for (let i = 0; i < nodes.length; i += 1) {
      const node = nodes[i];
      if (!node.dataset.side) continue;
      const next = nodes[i + 1];
      const grouped = !!next && !!next.dataset.side && next.dataset.side === node.dataset.side
        && rowTs(next) - rowTs(node) < GROUP_WINDOW_SECONDS;
      node.classList.toggle('grouped', grouped);
    }
    log.querySelectorAll(':scope > .chat-row[data-origin="telegram"][data-side="assistant"]').forEach(function (row) {
      window.MineruChatOriginRows.refreshAssistantLabel(row);
    });
  }

  // deps: {scroller, log, buildRow(event) -> Element|null, afterInsert(), onFatal(kind), isActive()}
  function create(deps) {
    const scroller = deps.scroller;
    const log = deps.log;
    const edge = document.createElement('div');
    edge.className = 'chat-history-edge';
    edge.setAttribute('role', 'status');
    log.parentNode.insertBefore(edge, log);

    let minSeq = null;          // smallest seq the live tail handed over
    let tailLoaded = false;
    let cursor = null;          // {before_seq, before_ts, before_hid} after the first page
    let hasMore = true;
    let stopped = false;        // 404/400/bad response: history unavailable for this page
    let inflight = false;
    let pending = null;         // a fetched page waiting for the scroll to settle
    let failures = 0;
    let consecutiveFailures = 0;   // every failed request for the current cursor, paced or not
    let paused = false;
    let retryTimer = null;
    let flushTimer = null;
    let generation = 0;
    let touching = false;
    let lastTouchAt = 0;
    let lastScrollAt = 0;
    let checkFrame = 0;
    const seenSeq = new Set();
    const seenHid = new Set();

    function setEdge(stateName) {
      edge.dataset.state = stateName;
      edge.textContent = EDGE_TEXT[stateName] || '';
      if (stateName === 'paused') {
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'chat-history-retry';
        retry.textContent = 'Retry';
        retry.addEventListener('click', resume);
        edge.appendChild(retry);
      }
      refreshEdgeVisibility();
    }

    // Hidden when history is unavailable or the log has no rows yet (then the empty-chat note shows).
    // Owned here, not by a CSS `:has()` rule: Playwright's WebKit left that rule's box stale at 0 x 0.
    function refreshEdgeVisibility() {
      const hide = edge.dataset.state === 'off' || !log.firstElementChild;
      if (edge.hidden !== hide) edge.hidden = hide;
    }
    setEdge('more');

    // ---- scroll anchoring -------------------------------------------------------

    // Runs `mutate` and keeps the first visible row where it was on screen.
    function anchored(mutate) {
      const top = scroller.getBoundingClientRect().top;
      let anchor = null;
      let offset = 0;
      for (let node = log.firstElementChild; node; node = node.nextElementSibling) {
        if (!isRowNode(node)) continue;
        const rect = node.getBoundingClientRect();
        if (rect.bottom > top + 1) { anchor = node; offset = rect.top - top; break; }
      }
      const fromBottom = scroller.scrollHeight - scroller.scrollTop;
      mutate();
      if (anchor && anchor.isConnected) {
        const delta = anchor.getBoundingClientRect().top - top - offset;
        if (delta) scroller.scrollTop += delta;
      } else {
        scroller.scrollTop = scroller.scrollHeight - fromBottom;
      }
    }

    // ---- inserting a page --------------------------------------------------------

    // A seq means a live-log event (whatever its origin claims); otherwise a store row keyed by hid.
    function itemKey(item) {
      if (finite(item.seq)) return 's:' + item.seq;
      return item.origin === 'import' && HID_PATTERN.test(item.hid || '') ? 'h:' + item.hid : null;
    }

    function comesBefore(item, node) {
      const ts = rowTs(node);
      if (!finite(ts)) return false;
      if (ts > item.ts) return true;
      return ts === item.ts && finite(item.seq) && finite(Number(node.dataset.seq)) && Number(node.dataset.seq) > item.seq;
    }

    function insertItems(items) {
      let inserted = 0;
      let node = log.firstElementChild;
      items.forEach(function (item) {
        let row = null;
        try { row = deps.buildRow(item); } catch (_) { row = null; }
        if (!row) return;
        row.dataset.history = '1';
        if (!row.dataset.ts) row.dataset.ts = String(item.ts);
        if (finite(item.seq)) row.dataset.seq = String(item.seq);
        // Items come oldest first, so the scan resumes where the previous one went in.
        while (node && (!isRowNode(node) || !comesBefore(item, node))) node = node.nextElementSibling;
        log.insertBefore(row, node);
        inserted += 1;
      });
      return inserted;
    }

    function usableItems(items) {
      return items.filter(function (item) {
        if (!item || typeof item !== 'object' || typeof item.type !== 'string' || !finite(item.ts)) return false;
        const key = itemKey(item);
        if (!key) return false;
        const seen = key.charAt(0) === 'h' ? seenHid : seenSeq;
        const id = key.slice(2);
        if (seen.has(id)) return false;
        seen.add(id);
        return true;
      });
    }

    function isIdle() {
      // A touch with no touch event for TOUCH_STALE_MS counts as over (its touchend can be lost
      // when the touched row is removed mid-touch).
      const touchActive = touching && Date.now() - lastTouchAt < TOUCH_STALE_MS;
      return !touchActive && Date.now() - lastScrollAt >= SCROLL_IDLE_MS;
    }

    function flush() {
      flushTimer = null;
      if (!pending) return;
      if (!deps.isActive()) return;   // enter() calls check(), which flushes the waiting page
      if (!isIdle()) { scheduleFlush(); return; }
      const page = pending;
      pending = null;
      if (page.generation !== generation) return;
      anchored(function () {
        if (insertItems(usableItems(page.items))) relayoutLog(log);
        cursor = page.next;
        hasMore = page.hasMore;
        setEdge(hasMore ? 'more' : 'end');
        deps.afterInsert();
      });
      scheduleCheck();
    }

    function scheduleFlush() {
      if (!flushTimer) flushTimer = window.setTimeout(flush, FLUSH_POLL_MS);
    }

    // ---- fetching ----------------------------------------------------------------

    function requestCursor() {
      if (cursor) return cursor;
      const fallback = deps.fallbackBeforeSeq();
      return { before_seq: minSeq !== null ? minSeq : fallback, before_ts: null, before_hid: null };
    }

    function buildUrl(c) {
      let url = '/api/chat/history?before_seq=' + c.before_seq;
      if (c.before_ts !== null && c.before_hid !== null) {
        url += '&before_ts=' + encodeURIComponent(String(c.before_ts)) + '&before_hid=' + c.before_hid;
      }
      return url + '&limit=' + PAGE_LIMIT;
    }

    // `next` must be a cursor the route accepts, and must move (else the page would repeat forever).
    function parseNext(next, sent) {
      if (!next || typeof next !== 'object') return null;
      const seq = next.before_seq;
      if (!Number.isInteger(seq) || seq < 0 || seq > MAX_SEQ) return null;
      const hasImported = next.before_ts !== null && next.before_ts !== undefined;
      if (hasImported !== (next.before_hid !== null && next.before_hid !== undefined)) return null;
      if (hasImported && (!finite(next.before_ts) || !HID_PATTERN.test(String(next.before_hid)))) return null;
      const parsed = { before_seq: seq, before_ts: hasImported ? next.before_ts : null, before_hid: hasImported ? next.before_hid : null };
      if (parsed.before_seq === sent.before_seq && parsed.before_ts === sent.before_ts && parsed.before_hid === sent.before_hid) return 'same';
      return parsed;
    }

    // A server that says when to come back (the route's cold-archive 503, a 429) sets the pace and
    // does not grow the backoff; anything else backs off 1, 2, 4 ... 30 s.
    function retryAfterMs(response) {
      const header = response && response.headers ? response.headers.get('Retry-After') : null;
      if (!header || !/^\d{1,5}$/.test(header.trim())) return null;
      return Math.min(Math.max(Number(header.trim()) * 1000, RETRY_AFTER_MIN_MS), RETRY_AFTER_MAX_MS);
    }

    function scheduleRetry(response) {
      consecutiveFailures += 1;
      if (consecutiveFailures >= MAX_CONSECUTIVE_FAILURES) { pause(); return; }
      let delay = retryAfterMs(response);
      if (delay === null) {
        failures += 1;
        delay = BACKOFF_STEPS_MS[Math.min(failures - 1, BACKOFF_STEPS_MS.length - 1)];
      }
      setEdge('retrying');
      window.clearTimeout(retryTimer);
      retryTimer = window.setTimeout(function () { retryTimer = null; check(); }, delay);
    }

    // Too many failures in a row for one cursor: stop asking until the owner taps Retry.
    function pause() {
      paused = true;
      setEdge('paused');
    }

    function resume() {
      paused = false;
      consecutiveFailures = 0;
      setEdge('loading');
      if (!inflight && !retryTimer) fetchPage();
    }

    function stopQuietly() {
      stopped = true;
      anchored(function () { setEdge('off'); });
    }

    async function fetchPage() {
      inflight = true;
      const myGeneration = generation;
      const sent = requestCursor();
      setEdge('loading');
      let response = null;
      let data = null;
      let timeout = 0;
      try {
        // A hung request must not block paging until reload: abort it and retry with backoff.
        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        timeout = window.setTimeout(function () { if (controller) controller.abort(); }, FETCH_TIMEOUT_MS);
        response = await fetch(buildUrl(sent), { credentials: 'same-origin', cache: 'no-store',
          signal: controller ? controller.signal : undefined });
        if (response.ok) data = await response.json();
      } catch (_) {
        response = null;   // network error, timeout, or a body cut mid-read
      }
      window.clearTimeout(timeout);
      inflight = false;
      if (myGeneration !== generation) { scheduleCheck(); return; }
      if (response && response.status === 401) { stopped = true; deps.onFatal('locked'); return; }
      if (response && (response.status === 404 || response.status === 400)) { stopQuietly(); return; }
      if (!response || response.status === 429 || response.status >= 500 || (response.ok && !data)) {
        scheduleRetry(response);
        return;
      }
      if (!response.ok || !data || !Array.isArray(data.items)) { stopQuietly(); return; }
      failures = 0;
      consecutiveFailures = 0;
      const next = parseNext(data.next, sent);
      if (next === null) { stopQuietly(); return; }
      const more = data.has_more === true && next !== 'same';
      pending = { generation: myGeneration, items: data.items, next: next === 'same' ? sent : next, hasMore: more };
      flush();
    }

    function nearTop() {
      return scroller.scrollTop <= NEAR_TOP_PX;
    }

    function check() {
      checkFrame = 0;
      if (pending) { scheduleFlush(); return; }
      if (stopped || paused || !hasMore || inflight || retryTimer || !tailLoaded || !deps.isActive()) return;
      if (!cursor && minSeq === null && deps.fallbackBeforeSeq() === null) return;   // no cursor yet: never guess seq 1
      if (!nearTop()) {
        if (edge.dataset.state === 'loading') setEdge('more');
        return;
      }
      fetchPage();
    }

    function scheduleCheck() {
      if (!checkFrame) checkFrame = window.requestAnimationFrame(check);
    }

    scroller.addEventListener('scroll', function () {
      lastScrollAt = Date.now();
      scheduleCheck();
    }, { passive: true });
    scroller.addEventListener('touchstart', function () { touching = true; lastTouchAt = Date.now(); }, { passive: true });
    scroller.addEventListener('touchmove', function () { lastTouchAt = Date.now(); }, { passive: true });
    scroller.addEventListener('touchend', function () { touching = false; lastScrollAt = Date.now(); }, { passive: true });
    scroller.addEventListener('touchcancel', function () { touching = false; }, { passive: true });

    // ---- coordinator hooks --------------------------------------------------------

    // Every event the live stream handed over (rows or not): the smallest seq is the first cursor.
    // Every live seq is also marked seen, so a history page that overlaps the tail draws nothing twice.
    // Events carrying meta.lock never set the cursor: compaction prepends a copy of the newest lock
    // event, with its OLD seq, to the live log, and starting below it would skip every archived
    // event between that seq and the first kept one.
    function noteLive(events, initial) {
      (events || []).forEach(function (event) {
        if (!event || !finite(event.seq)) return;
        seenSeq.add(String(event.seq));
        const meta = event.meta;
        if (meta && typeof meta === 'object' && 'lock' in meta) return;
        if (minSeq === null || event.seq < minSeq) minSeq = event.seq;
      });
      // The first rows can show the edge row above them: keep the visible row where it is.
      if (edge.hidden && edge.dataset.state !== 'off' && log.firstElementChild) anchored(refreshEdgeVisibility);
      if (initial) tailLoaded = true;
      scheduleCheck();
    }

    // A full reload of the transcript: drop the history rows, start the cursor over.
    function reset() {
      generation += 1;
      pending = null;
      cursor = null;
      hasMore = true;
      stopped = false;
      paused = false;
      failures = 0;
      consecutiveFailures = 0;
      minSeq = null;
      tailLoaded = false;   // re-armed by the next tail (an initial batch, or the cached boot)
      window.clearTimeout(retryTimer);
      retryTimer = null;
      seenSeq.clear();
      seenHid.clear();
      log.querySelectorAll(':scope > [data-history="1"]').forEach(function (row) { row.remove(); });
      relayoutLog(log);
      setEdge('more');
    }

    return { noteLive, reset, check: scheduleCheck, edge: edge };
  }

  window.MineruChatHistory = { create, relayoutLog };
})();
