/*
 * Chat tab coordinator: owns the chat view's state and wires the helpers.
 *
 *   chat_cache.js     on-device history (gate off only): rendered at boot, then only newer events fetched
 *   chat_pending_store.js sends not yet confirmed, kept across reloads
 *   chat_ack_marks.js the spinner / check / double-check beside owner messages
 *   chat_stream.js    tail + SSE + catch-up; hands over each event once, in seq order
 *   chat_outbox.js    POSTs with retry, keyed by client_msg_id
 *   chat_owner_rows.js owner rows: optimistic sends, echoes, undelivered/delivered markers
 *   chat_render.js    row DOM (bubbles, status line, notices, day separators)
 *   chat_composer.js  text / passphrase field and the Send-or-Stop button
 *   chat_viewport.js  iOS keyboard sync and bottom anchoring
 *   chat_banner.js    the notifications banner
 *   chat_presence.js  the visible-heartbeat POSTs
 *   chat_outer_pane.js mobile: header back button + edge swipe to the folder pane
 *   chat_media.js     attachments: 📎 sheet, paste, tray, voice (its own header lists the rest)
 *   chat_bubble_actions.js touch: long-press menu (Copy / Quote / Select) and swipe-to-quote
 *
 * State lives here: the live turns (header "typing" line, live step line, Stop), the lock mode
 * (latest event carrying meta.lock), row grouping. Owner rows live in chat_owner_rows.js.
 * Event meanings are pinned in the phase-2 contract (§2 table, §11, §15).
 *
 * DOM: `#chat-log` holds confirmed rows in seq order; `#chat-pending` holds
 * optimistic owner rows until their user_msg echo moves them into the log.
 */
(function () {
  'use strict';

  const R = () => window.MineruChatRender;
  const Cache = () => window.MineruChatCache;
  const Marks = () => window.MineruChatAckMarks;
  const Pending = () => window.MineruChatPendingStore;
  // Cached rows drawn before the first paint; older ones follow in idle chunks.
  const FIRST_PAINT_EVENTS = 80;
  const IDLE_CHUNK_EVENTS = 60;
  // "Connecting…" only after this long without a live connection.
  const CONNECTING_HINT_DELAY_MS = 1500;
  const MAX_CACHED_RENDER_EVENTS = 300;
  const GROUP_WINDOW_SECONDS = 120;
  // A turn with no event for this long is treated as over (guards a lost turn_end).
  const STALE_TURN_SECONDS = 15 * 60;
  const UNLOCK_HINT_TIMEOUT_MS = 20000;
  const JUMP_BUTTON_SLACK_PX = 240;

  const state = {
    initialized: false, active: false, fatal: null,
    stream: null, outbox: null, owner: null, composer: null, viewport: null, outerPane: null, media: null, bubbleActions: null,
    turns: new Map(),          // turn_id -> {lastTs, ended, statusEl}
    locked: false,
    last: { dayKey: null, side: null, ts: 0, row: null },
    presence: null, unlockTimer: null, lastAppended: null,
    initialBatch: false, initialBatchLock: null,
    logTarget: null,           // where appendRow writes (#chat-log, or a fragment for older cached rows)
    gate: null,                // 'off' | 'on' once the server said (cached: 'off')
    cacheEnabled: false, booted: false, liveSeen: false, replaying: false,
    connTimer: null, expiredRow: null,
    renderGeneration: 0,       // bumped by onLogReset: idle chunks of an older render stop
  };

  // Chat chrome nodes are captured once in init(), before any bubble exists, so a
  // later lookup can never resolve to an element injected inside rendered content.
  const CHROME_IDS = [
    'app-shell', 'chat-view', 'chat-conn', 'chat-banner', 'chat-scroll', 'chat-empty', 'chat-unavailable',
    'chat-log', 'chat-pending', 'chat-header-typing', 'chat-menu', 'sidebar', 'chat-jump', 'chat-composer', 'chat-input', 'chat-pass',
    'chat-send', 'chat-hint',
    'chat-attach', 'chat-tray', 'chat-mic', 'chat-voice-bar', 'chat-voice-timer', 'chat-voice-cancel',   // media hook
  ];
  const nodes = {};
  function $(id) { return nodes[id]; }

  // ---- event application ---------------------------------------------------

  function appendRow(row, ts, side) {
    const log = state.logTarget || $('chat-log');
    const dayKey = R().dayKey(ts || Date.now() / 1000);
    if (dayKey !== state.last.dayKey) {
      log.appendChild(R().buildDaySeparator(ts || Date.now() / 1000));
      state.last = { dayKey: dayKey, side: null, ts: 0, row: null };
    }
    const prev = state.last;
    if (side && prev.side === side && prev.row && ts - prev.ts < GROUP_WINDOW_SECONDS) {
      prev.row.classList.add('grouped');
    }
    log.appendChild(row);
    state.lastAppended = row;
    state.last = { dayKey: dayKey, side: side, ts: ts, row: side ? row : null };
  }

  function turnFor(turnId, ts) {
    const key = turnId || 'none';
    let turn = state.turns.get(key);
    if (!turn) {
      turn = { lastTs: ts, ended: false, statusEl: null };
      state.turns.set(key, turn);
    }
    turn.lastTs = Math.max(turn.lastTs || 0, ts || 0);
    return turn;
  }

  function applyEvent(event) {
    const meta = event.meta || {};
    const ts = event.ts || Date.now() / 1000;
    switch (event.type) {
      case 'user_msg':
        appendRow(state.owner.rowForUserMsg(event, ts), ts, 'owner');
        return true;
      case 'bubble_final':
        appendRow(R().buildAssistantRow(event.body || '', ts), ts, 'assistant');
        if (event.turn_id) turnFor(event.turn_id, ts);
        if (meta.lock === 'unlocked') applyLockEvent(false);
        return true;
      case 'delivery':
        if (event.body) appendRow(R().buildAssistantRow(event.body, ts), ts, 'assistant');
        return !!event.body;
      case 'notice': {
        // A lock-state or delivery-marker notice may carry no body: it draws nothing.
        const text = typeof event.body === 'string' ? event.body.trim() : '';
        state.owner.applyMarker(meta);
        window.MineruChatMediaRender.applyDeliveryMarker(meta);   // media hook: "Transcribing…" only while delivered
        if (meta.transcript) window.MineruChatMediaRender.applyTranscript(meta.transcript);   // media hook
        if (text) appendRow(R().buildNoticeRow(event.body, meta.level), ts, null);
        if (meta.lock === 'locked' || meta.lock === 'unlocked') applyLockEvent(meta.lock === 'locked');
        return !!text;
      }
      case 'media':   // media hook: an outbound photo or video from a delivery script
        appendRow(window.MineruChatMediaRender.buildMediaEventRow(event, ts), ts, 'assistant');
        return true;
      case 'turn_start':
        turnFor(event.turn_id, ts).ended = false;
        return false;
      case 'typing':
        turnFor(event.turn_id, ts);
        return false;
      case 'status': {
        // Only TOOL lines are steps (notices arrive as notice events); no tool line, no row.
        const toolLines = R().toolLinesOnly(meta.lines);
        if (!toolLines.length) return false;
        const turn = turnFor(event.turn_id, ts);
        // Outside a turn (null turn_id) a group is reused only while it is still the newest row.
        const reusable = event.turn_id ? turn.statusEl : (turn.statusEl === state.lastAppended ? turn.statusEl : null);
        if (!reusable) {
          turn.statusEl = R().buildStatusGroup();
          appendRow(turn.statusEl, ts, null);
        }
        R().appendStatusLines(turn.statusEl, toolLines);
        return false;
      }
      case 'turn_end':
        turnFor(event.turn_id, ts).ended = true;
        return false;
      case 'ack':
        Marks().applyAck(meta, { instant: state.replaying });
        return false;
      default:
        return false; // bubble_delta: nothing to draw
    }
  }

  // One pass over the turns: drops ended ones, marks each turn's step line live or settled,
  // and reports whether any real turn is still running.
  function sweepTurns() {
    const now = Date.now() / 1000;
    let live = false;
    state.turns.forEach(function (turn, key) {
      const running = !turn.ended && now - turn.lastTs <= STALE_TURN_SECONDS && key !== 'none';
      if (turn.statusEl) R().setStatusLive(turn.statusEl, running);
      if (turn.ended && key !== 'none') state.turns.delete(key);
      if (running) live = true;
    });
    return live;
  }

  function refreshTurnUi() {
    const live = sweepTurns();
    const typing = $('chat-header-typing');
    if (typing.hidden === live) typing.hidden = !live;
    state.composer.setTurnActive(live);
  }

  // A lock event in the page-load batch is history: only the batch's final state is applied,
  // once, after it (so a log holding both states is not a switch on load).
  function applyLockEvent(locked) {
    if (state.initialBatch) { state.initialBatchLock = locked; return; }
    setLocked(locked, { verdict: true });
  }

  function applyAll(events) {
    let added = false;
    events.forEach(function (event) {
      // One malformed event must not hide the rest of the batch.
      try {
        if (applyEvent(event)) added = true;
      } catch (_) { /* skipped */ }
    });
    return added;
  }

  function onStreamEvents(events, options) {
    const wasNearBottom = state.viewport.isNearBottom();
    state.initialBatch = !!options.initial;
    state.initialBatchLock = null;
    state.replaying = !!options.initial;
    const added = applyAll(events);
    state.replaying = false;
    state.initialBatch = false;
    if (state.initialBatchLock !== null) setLocked(state.initialBatchLock, { verdict: true });
    if (state.cacheEnabled && events.length) {
      Cache().putEvents(events, { lastSeq: state.stream.lastSeq() });
    }
    if (!state.liveSeen) {
      state.liveSeen = true;   // first server batch: history is now known, so leftovers can be judged
      if (state.cacheEnabled) Pending().list().then(restorePendingRows);
    }
    state.owner.rearm();   // releases only what this page sent and a 423 held (never history)
    refreshTurnUi();
    if (options.initial) {
      $('chat-empty').hidden = $('chat-log').childElementCount > 0;
    } else if (added) {
      $('chat-empty').hidden = true;
    }
    if (options.initial || wasNearBottom) {
      state.viewport.pinToBottom();
    } else {
      state.viewport.remember();
      if (added) $('chat-jump').hidden = false;
    }
  }

  // ---- lock, fatal, connection ---------------------------------------------

  // options.verdict: a lock event from the log (ends a pending "Checking…").
  // Lock reports from hello / events responses only move the mode when it changed.
  // options.provisional: the lock state cached on the device (contract #22), until the server reports.
  function setLocked(locked, options) {
    const verdict = !!(options && options.verdict);
    const provisional = !!(options && options.provisional);
    const confirming = !provisional && state.composer.isProvisional();   // the first live report after a cached one
    const changed = state.locked !== locked || !state.composer.lockKnown() || confirming;   // the first report always reaches the composer
    if (!changed && !verdict) return;
    state.locked = locked;
    window.clearTimeout(state.unlockTimer);
    state.composer.setLocked(locked, { provisional: provisional });
    if (state.cacheEnabled && !provisional) Cache().setMeta('lock', locked ? 'locked' : 'unlocked');
    state.media.setLocked(locked);   // media hook
    if (!changed) state.composer.showHint('');   // a same-mode verdict ends "Checking…"; a switch shows its own hint
    if (!locked) { state.owner.rearm(); state.media.rearm(); }
  }

  function onFatal(kind) {
    if (state.fatal) return;
    if (kind === 'locked') {
      // A 401: the server now has a passphrase gate. Nothing stays on this device.
      const gateWasOff = state.gate === 'off';
      state.cacheEnabled = false;
      Pending().setEnabled(false);
      Cache().wipe(true);
      if (gateWasOff) { showSessionExpired(); return; }
      state.fatal = kind;
      // Same place the gate sends any navigation: the lock screen.
      window.location.assign('/lock#chat');
      return;
    }
    state.fatal = kind;
    state.stream.stop();
    stopPresence();
    state.composer.setEnabled(false);
    $('chat-header-typing').hidden = true;
    $('chat-conn').hidden = true;
    $('chat-banner').dataset.disabled = '1';
    $('chat-banner').hidden = true;
    $('chat-unavailable').hidden = false;
    $('chat-empty').hidden = true;
  }

  // The gate was off and a request got 401: keep history and draft on screen, offer one reload (never a loop).
  function showSessionExpired() {
    state.fatal = 'expired';
    state.stream.stop();
    stopPresence();
    if (state.expiredRow) return;
    const row = R().el('div', 'chat-expired');
    row.setAttribute('role', 'status');
    row.appendChild(R().el('span', 'chat-expired-text', 'Session expired'));
    const reload = R().el('button', 'chat-expired-reload', 'Reload');
    reload.type = 'button';
    reload.addEventListener('click', function () { window.location.reload(); });
    row.appendChild(reload);
    $('chat-composer').insertBefore(row, $('chat-composer').firstChild);
    state.expiredRow = row;
  }

  // "Connecting…" waits CONNECTING_HINT_DELAY_MS (a cached chat is already usable) and is a quiet dot.
  function onConnection(connection) {
    const pill = $('chat-conn');
    window.clearTimeout(state.connTimer);
    state.connTimer = null;
    if (connection === 'live') { pill.hidden = true; return; }
    const show = function () {
      pill.classList.toggle('chat-conn-dot', connection !== 'offline');
      pill.textContent = connection === 'offline' ? 'Offline · retrying' : '';
      pill.setAttribute('aria-label', connection === 'offline' ? 'Offline, retrying' : 'Connecting');
      pill.title = connection === 'offline' ? 'Offline · retrying' : 'Connecting…';
      pill.hidden = false;
    };
    if (connection === 'offline' || !pill.hidden) { show(); return; }
    state.connTimer = window.setTimeout(show, CONNECTING_HINT_DELAY_MS);
  }

  // Events responses say whether the passphrase gate is off (cache allowed) and which log this is.
  function onServerInfo(info) {
    if (info.gate === 'off' && state.gate !== 'off') {
      state.gate = 'off';
      state.cacheEnabled = true;
      Pending().setEnabled(true);
      Cache().setMeta('gate', 'off');
    } else if (info.gate === 'on' && state.gate !== 'on') {
      state.gate = 'on';   // the operator locks this app: keep nothing on the device
      state.cacheEnabled = false;
      Pending().setEnabled(false);
      Cache().wipe(true);
    }
    if (state.cacheEnabled && info.logId) Cache().setMeta('logId', info.logId);
    if (!state.feedsRefreshed) {
      state.feedsRefreshed = true;
      refreshFeedDirs();
    }
    window.dispatchEvent(new CustomEvent('mineru-chat-live'));
  }

  // The live feed dirs for path links (one shared /api/feeds), kept on the device as ids and dirs only.
  function refreshFeedDirs() {
    window.MineruApi.sharedFeeds().then(function (data) {
      const minimal = { feeds: ((data && data.feeds) || []).map(function (feed) {
        return { id: feed && feed.id, dirs: (feed && Array.isArray(feed.dirs)) ? feed.dirs : [] };
      }) };
      if (window.MineruChatLinks && window.MineruChatLinks.seedFeedDirs) window.MineruChatLinks.seedFeedDirs(minimal, true);
      if (state.cacheEnabled) Cache().setMeta('feeds', minimal);
    }).catch(function () { /* the links wait for the next open */ });
  }

  // The server's log is not the one the cache came from: forget the cache and the rows drawn from it.
  function onLogReset() {
    state.renderGeneration += 1;
    Cache().wipe(false);
    $('chat-log').innerHTML = '';
    state.turns.clear();
    state.last = { dayKey: null, side: null, ts: 0, row: null };
    state.lastAppended = null;
    Marks().reset();
    state.owner = createOwnerRows();
    state.owner.attachOutbox(state.outbox);
  }

  // ---- boot from the on-device cache ----------------------------------------

  // Sends a reload left unconfirmed come back as "Not sent · Retry" rows; keep the newest in view.
  function restorePendingRows(records) {
    if (!records.length) return;
    const wasNearBottom = state.viewport.isNearBottom();
    state.owner.restorePending(records);
    if (wasNearBottom) state.viewport.pinToBottom();
  }

  function renderOlderChunk(older, done) {
    const fragment = document.createDocumentFragment();
    const savedLast = state.last;
    const savedAppended = state.lastAppended;
    state.logTarget = fragment;
    state.last = { dayKey: null, side: null, ts: 0, row: null };
    state.replaying = true;
    state.initialBatch = true;   // lock events in old history never move the mode
    applyAll(older);
    state.initialBatch = false;
    state.initialBatchLock = null;
    state.replaying = false;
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
    log.insertBefore(fragment, log.firstChild);
    scroller.scrollTop = scroller.scrollHeight - fromBottom;   // keep what is on screen still
    done();
  }

  function whenIdle(callback) {
    if ('requestIdleCallback' in window) window.requestIdleCallback(callback, { timeout: 500 });
    else window.setTimeout(callback, 50);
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
    applyAll(events.slice(split));
    state.initialBatch = false;   // history locks are ignored here: the cached `lock` is the state
    state.initialBatchLock = null;
    state.replaying = false;
    setLocked(cached.meta.lock !== 'unlocked', { provisional: true });
    state.stream.seed(cached.meta.lastSeq, cached.meta.logId);
    $('chat-empty').hidden = $('chat-log').childElementCount > 0;
    state.viewport.pinToBottom();
    refreshTurnUi();
    try { performance.mark('chat-cache-rendered'); } catch (_) { /* old browsers */ }
    Pending().list().then(restorePendingRows);
    let older = events.slice(0, split);
    const generation = state.renderGeneration;
    function nextChunk() {
      if (!older.length || generation !== state.renderGeneration) return;
      const chunk = older.slice(-IDLE_CHUNK_EVENTS);
      older = older.slice(0, -IDLE_CHUNK_EVENTS);
      renderOlderChunk(chunk, function () { if (older.length) whenIdle(nextChunk); });
    }
    if (older.length) whenIdle(nextChunk);
  }

  async function bootThenStart() {
    if (!state.booted) {
      state.booted = true;
      let cached = null;
      try { cached = await Cache().initialRead(); } catch (_) { cached = null; }
      if (cached && cached.events.length && state.active && !state.fatal) {
        try { renderCached(cached); } catch (_) { onLogReset(); }
      }
    }
    if (!state.active || state.fatal) return;
    state.stream.start();
  }

  // ---- composer actions ----------------------------------------------------

  function sendText(text) {
    state.owner.sendText(text);
    $('chat-empty').hidden = true;
    state.viewport.pinToBottom();
  }

  // media hook: one Send with chips becomes several messages, queued in order by chat_media.js.
  function sendAttachments(text) {
    state.media.sendTray(text);
  }

  // media hook: one message of the queue; returns its client_msg_id.
  function sendAttachmentGroup(group, caption) {
    const id = state.owner.sendText(caption || '', group);
    $('chat-empty').hidden = true;
    state.viewport.pinToBottom();
    return id;
  }

  function onOwnerLocked(hint) {
    setLocked(true);
    state.composer.showHint(hint);
  }

  async function unlock(passphrase) {
    state.composer.showHint('Checking…');
    const result = await window.MineruChatOutbox.postJson('/api/chat/unlock', {
      client_msg_id: window.MineruChatOutbox.newClientMsgId(), passphrase: passphrase,
    });
    if (result.status === 401 || result.status === 404) return onFatal(result.status === 401 ? 'locked' : 'unavailable');
    if (result.status === 429) return state.composer.showHint('Too many tries. Wait a minute, then try again.', 'error');
    if (result.status !== 200) return state.composer.showHint('Could not reach the server. Try again.', 'error');
    // The verdict arrives as a lock event; clear the hint if it never does.
    state.unlockTimer = window.setTimeout(function () {
      if (state.locked) state.composer.showHint('');
    }, UNLOCK_HINT_TIMEOUT_MS);
  }

  async function stopTurn() {
    const result = await window.MineruChatOutbox.postJson('/api/chat/pause', {
      client_msg_id: window.MineruChatOutbox.newClientMsgId(),
    });
    if (result.status === 401 || result.status === 404) return onFatal(result.status === 401 ? 'locked' : 'unavailable');
    if (result.status !== 200) state.composer.stopFailed();
  }

  function startPresence() { state.presence.start(); }
  function stopPresence() { state.presence.stop(); }

  function onVisibility() {
    if (!state.active || state.fatal) return;
    if (document.visibilityState === 'visible') {
      startPresence();
      window.MineruChatBanner.refresh($('chat-banner'));
    } else {
      stopPresence();
    }
  }

  // ---- lifecycle -----------------------------------------------------------

  function init() {
    state.initialized = true;
    CHROME_IDS.forEach(function (id) { nodes[id] = document.getElementById(id); });
    state.presence = window.MineruChatPresence.create(window.MineruChatOutbox.newClientMsgId(),
      function () { return state.active && !state.fatal; });
    state.composer = window.MineruChatComposer.attach({
      form: $('chat-composer'), input: $('chat-input'), pass: $('chat-pass'),
      button: $('chat-send'), hint: $('chat-hint'),
    }, {
      onSend: sendText, onUnlock: unlock, onStop: stopTurn,
      onSendAttachments: sendAttachments,   // media hook
      attachments: { count: function () { return state.media ? state.media.attachments.count() : 0; },
        ready: function () { return !!state.media && state.media.attachments.ready(); } },
    });
    // media hook: a 401 on a media fetch means the cookie is gone, like any other chat request.
    window.MineruChatMediaQueue.setUnauthorizedHandler(function () { onFatal('locked'); });
    state.media = window.MineruChatMedia.attach({   // media hook
      form: $('chat-composer'), input: $('chat-input'), attachButton: $('chat-attach'), tray: $('chat-tray'),
      mic: $('chat-mic'), voiceBar: $('chat-voice-bar'), voiceTimer: $('chat-voice-timer'),
      voiceCancel: $('chat-voice-cancel'), sheetHost: $('chat-view'),
    }, {
      refreshComposer: function () { state.composer.refresh(); },
      showHint: function (text, tone) { state.composer.showHint(text, tone); },
      onLocked: onOwnerLocked,
      onFatal: onFatal,
      sendGroup: sendAttachmentGroup,
    });
    state.viewport = window.MineruChatViewport.attach($('chat-view'), state.composer.fields, $('chat-scroll'));
    state.owner = createOwnerRows();
    state.outbox = window.MineruChatOutbox.create({
      onState: function (id, outboxState, entry) {
        state.owner.onOutboxState(id, outboxState, entry);
        state.media.onOutboxState(id, outboxState);   // media hook: the in-order send queue
      },
      onFatal: onFatal,
    });
    state.owner.attachOutbox(state.outbox);
    state.stream = window.MineruChatStream.create({
      onEvents: onStreamEvents, onConnection: onConnection, onFatal: onFatal,
      onServerInfo: onServerInfo, onLogReset: onLogReset,
      onLock: function (lock, info) {
        const firstReport = !state.composer.lockKnown();
        setLocked(lock === 'locked');
        // Nothing published yet (lock null): treated as locked, like the server; say why.
        if (firstReport && info && info.unknown) {
          const wasNearBottom = state.viewport.isNearBottom();
          state.composer.showHint('The assistant has not reported its lock state yet. Unlock to continue.');
          // The hint grows the composer; keep the newest message in view.
          if (wasNearBottom) state.viewport.pinToBottom();
        }
      },
    });
    state.outerPane = window.MineruChatOuterPane.attach({
      menuButton: $('chat-menu'), chatView: $('chat-view'), sidebar: $('sidebar'), shell: $('app-shell'),
      composer: $('chat-composer'), onOpen: openOuterPane,
    });
    state.bubbleActions = window.MineruChatBubbleActions.attach({
      scroller: $('chat-scroll'), input: $('chat-input'), copyText: R().copyText,
    });
    // iOS's status-bar tap only scrolls the page, never this inner list: the header title stands in.
    $('chat-view').querySelector('.chat-header').addEventListener('click', function (event) {
      if (event.target.closest('button')) return;   // the "<" keeps its own meaning
      if (!window.matchMedia('(hover: none) and (pointer: coarse)').matches) return;   // desktop: select the name
      $('chat-scroll').scrollTo({ top: 0, behavior: 'smooth' });
    });
    $('chat-jump').addEventListener('click', function () {
      $('chat-jump').hidden = true;
      $('chat-scroll').scrollTo({ top: $('chat-scroll').scrollHeight, behavior: 'smooth' });
    });
    // The jump-to-latest chevron shows whenever the reader is well above the newest message.
    $('chat-scroll').addEventListener('scroll', function () {
      $('chat-jump').hidden = state.viewport.isNearBottom(JUMP_BUTTON_SLACK_PX);
    }, { passive: true });
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pagehide', function () { if (state.active) stopPresence(); });
    window.setInterval(function () { if (state.active) refreshTurnUi(); }, 30000);
  }

  function createOwnerRows() {
    return window.MineruChatOwnerRows.create({
      pendingEl: $('chat-pending'),
      isLocked: function () { return state.locked; },
      onLocked: onOwnerLocked,
      restoreDraft: function (text) { state.composer.restoreDraft(text); },
      restoreAttachments: function (records) { state.media.restore(records); },   // media hook
    });
  }

  // sw_update.js reloads into a new build only when nothing would be lost.
  function isIdleForReload() {
    if (!state.initialized) return true;
    return state.composer.isEmpty() && !state.outbox.inFlight() && !(state.media && state.media.attachments.count());
  }

  function enter() {
    if (!state.initialized) init();
    const shell = $('app-shell');
    shell.classList.add('chat-active');
    document.documentElement.classList.add('chat-open');
    $('chat-view').hidden = false;
    state.outerPane.chatEntered();
    if (state.active) return;
    state.active = true;
    if (state.fatal) return;
    bootThenStart();
    startPresence();
    // The notifications banner waits for the first live answer (it never competes with history).
    if (state.liveSeen) window.MineruChatBanner.refresh($('chat-banner'));
    else window.addEventListener('mineru-chat-live', function () { if (state.active) window.MineruChatBanner.refresh($('chat-banner')); }, { once: true });
    state.viewport.pinToBottom();
    state.composer.focusIfDesktop();
  }

  function leave() {
    if (!state.active) return;
    state.active = false;
    $('app-shell').classList.remove('chat-active');
    document.documentElement.classList.remove('chat-open');
    // Blur before hiding, so the field's blur (the viewport's "focused" flag) always fires.
    if (document.activeElement && $('chat-view').contains(document.activeElement)) document.activeElement.blur();
    $('chat-view').hidden = true;
    // An unsent passphrase never outlives the view.
    if ($('chat-pass').value) {
      $('chat-pass').value = '';
      $('chat-pass').dispatchEvent(new Event('input'));
    }
    state.viewport.reset();
    state.media.leave();   // media hook: a recording in progress is discarded
    state.bubbleActions.close();
    if (state.fatal) return;
    state.stream.stop();
    stopPresence();
  }

  // Mobile: the folder pane (sidebar, stack level 0) is the way to Inbox / Library / Pulse,
  // since the chat has no tab bar. Through the shell (it calls leave()), so its tab state
  // stays true; no history push, like the Inbox list's back button, so #chat stays the reload target.
  function openOuterPane() {
    if (!state.active) return;
    window.MineruShell.switchTab('inbox', { fromHistory: true, skipEnter: true });
    window.MineruShell.setStackLevel(0);
  }

  window.MineruChat = { enter, leave, openOuterPane, isIdleForReload };
})();
