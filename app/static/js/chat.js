/*
 * Chat tab coordinator: owns the chat view's state and wires the helpers.
 *
 *   chat_cache.js     on-device history (gate off only): rendered at boot, then only newer events fetched
 *   chat_events.js    one log event -> rows / turn / lock / ack updates (appendRow, the turn table)
 *   chat_boot.js      draws the cached history at boot; forgets it on a log reset or when chat goes away
 *   chat_pending_store.js sends not yet confirmed, kept across reloads
 *   chat_ack_marks.js the spinner / check / double-check beside owner messages
 *   chat_stream.js    tail + SSE + catch-up; hands over each event once, in seq order
 *   chat_outbox.js    POSTs with retry, keyed by client_msg_id
 *   chat_owner_rows.js owner rows: optimistic sends, echoes, undelivered/delivered markers
 *   chat_render.js    row DOM (bubbles, time stamps, copy icon, step block, notices, day separators)
 *   chat_step_lines.js the step block's lines: glyph per tool kind, label, one-line detail
 *   chat_composer.js  text / passphrase field and the Send-or-Stop button
 *   chat_viewport.js  iOS keyboard sync and bottom anchoring
 *   chat_banner.js    the notifications banner
 *   chat_presence.js  the visible-heartbeat POSTs
 *   chat_outer_pane.js mobile: header back button + edge swipe to the folder pane
 *   chat_media.js     attachments: 📎 sheet, paste, tray, voice (its own header lists the rest)
 *   chat_bubble_actions.js touch: long-press menu (Copy / Quote / Select)
 *   chat_time_reveal.js    touch: swipe left to slide the times into view
 *   chat_origin_rows.js  [origin hook] rows mirrored from Telegram (origin "telegram") and imported ones
 *   chat_delivery_rows.js  announcements from scripts (`delivery`, delivered photos): rows only, no state
 *   chat_history.js      [origin hook] "Load older": pages older history in above the tail
 *
 * [origin hook] Telegram-origin events (chat_events.js -> chat_origin_rows.js) never touch state.turns, the lock
 * mode, delivery markers, acks or transcripts: they never start typing / the working line, never end
 * a web turn, never show send state. Every log row carries dataset.ts / dataset.side so
 * chat_history.js can insert older rows by time and regroup the log. With the device cache the
 * drawn cached events are history's live tail (chat_boot.js), and paging waits for its idle chunks.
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
  const Pending = () => window.MineruChatPendingStore;
  // "Connecting…" only after this long without a live connection.
  const CONNECTING_HINT_DELAY_MS = 1500;
  // A 401 waits at most this long for the cache wipe before going to the lock screen.
  const LOCK_WIPE_WAIT_MS = 2000;
  const UNLOCK_HINT_TIMEOUT_MS = 20000;
  const JUMP_BUTTON_SLACK_PX = 240;

  const state = {
    initialized: false, active: false, fatal: null,
    stream: null, outbox: null, owner: null, composer: null, viewport: null, outerPane: null, media: null, bubbleActions: null, timeReveal: null,
    turns: new Map(),          // turn_id -> {lastTs, ended, statusEl}
    locked: false,
    last: { dayKey: null, side: null, ts: 0, row: null },
    presence: null, unlockTimer: null, lastAppended: null,
    history: null, mirroredStatus: new Map(),   // [origin hook] turn_id -> step group of a mirrored turn
    initialBatch: false, initialBatchLock: null,
    logTarget: null,           // where appendRow writes (#chat-log, or a fragment for older cached rows)
    gate: null,                // 'off' | 'on' once the server said (cached: 'off')
    cacheEnabled: false, liveSeen: false, replaying: false, olderReplay: false,
    olderChunksPending: false, // cached older chunks still to draw: history paging waits (chat_boot.js)
    connTimer: null, boot: null, events: null,
    renderGeneration: 0,       // bumped when rendered rows are forgotten: idle chunks of an older render stop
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

  // ---- event application (chat_events.js) -------------------------------------

  function applyAll(events) { return state.events.applyAll(events); }

  // [origin hook] After chat_history.js inserted a page: the append path continues from the DOM's last row.
  function afterHistoryInsert() {
    const log = $('chat-log');
    const lastRow = log.lastElementChild;
    if (lastRow && lastRow.dataset.ts) {
      const ts = Number(lastRow.dataset.ts);
      const side = lastRow.dataset.side || null;
      state.last = { dayKey: R().dayKey(ts), side: side, ts: ts, row: side ? lastRow : null };
    }
    if (log.childElementCount) $('chat-empty').hidden = true;
  }

  function refreshTurnUi() {
    const live = state.events.sweepTurns();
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

  function onStreamEvents(events, options) {
    const wasNearBottom = state.viewport.isNearBottom();
    state.initialBatch = !!options.initial;
    state.initialBatchLock = null;
    if (options.initial) state.history.reset();   // [origin hook] a tail reload starts history over
    state.replaying = !!(options.initial || options.catchUp);   // history draws instantly (no appear motion)
    const added = applyAll(events);
    state.replaying = false;
    state.initialBatch = false;
    if (state.initialBatchLock !== null) setLocked(state.initialBatchLock, { verdict: true });
    if (state.cacheEnabled && events.length) {
      Cache().putEvents(events, { lastSeq: state.stream.lastSeq() });
    }
    if (!state.liveSeen) {
      state.liveSeen = true;   // first server batch: history is now known, so leftovers can be judged
      if (state.cacheEnabled) Pending().list().then(state.boot.restorePendingRows);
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
    state.history.noteLive(events, !!options.initial);   // [origin hook] after the pin, so near-top is real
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
      // A 401: the server now has a passphrase gate. Nothing stays on this device, nor on screen.
      state.fatal = kind;
      state.stream.stop();
      stopPresence();
      // Same place the gate sends any navigation: the lock screen, once the store is empty
      // (a navigation aborts an unfinished IndexedDB transaction). Bounded, so a stuck wipe still moves on.
      const toLock = function () { window.location.assign('/lock#chat'); };
      Promise.race([state.boot.forgetEverything(), new Promise(function (resolve) { window.setTimeout(resolve, LOCK_WIPE_WAIT_MS); })])
        .then(toLock, toLock);
      return;
    }
    state.fatal = kind;
    state.stream.stop();
    stopPresence();
    // Chat is turned off on the server: the cached history goes, so the notice below is what shows.
    state.boot.forgetEverything();
    state.composer.setEnabled(false);
    $('chat-header-typing').hidden = true;
    $('chat-conn').hidden = true;
    $('chat-banner').dataset.disabled = '1';
    $('chat-banner').hidden = true;
    $('chat-unavailable').hidden = false;
    $('chat-empty').hidden = true;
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
    } else if (info.gate === 'on' && state.gate !== 'on') {
      state.gate = 'on';   // the operator locks this app: keep nothing on the device
      state.cacheEnabled = false;
      Pending().setEnabled(false);
      Cache().wipe(true);
    }
    // Written on every report: a log reset wipes meta, and the next open needs gate + logId to use the cache.
    if (state.cacheEnabled) {
      Cache().setMeta('gate', 'off');
      if (info.logId) Cache().setMeta('logId', info.logId);
    }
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

  // Every enter() waits for the same cache boot, so cached rows can never land on top of a live tail.
  async function bootThenStart() {
    await state.boot.boot();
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
    state.events = window.MineruChatEvents.create({ state: state, node: $, applyLockEvent: applyLockEvent });
    state.boot = window.MineruChatBoot.create({
      state: state, node: $, applyAll: applyAll, setLocked: setLocked,
      applyDeliveryState: function (events) { state.events.applyDeliveryState(events); },
      refreshTurnUi: refreshTurnUi, createOwnerRows: createOwnerRows,
    });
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
      onServerInfo: onServerInfo, onLogReset: function () { state.boot.logReset(); },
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
    state.history = window.MineruChatHistory.create({   // [origin hook]
      scroller: $('chat-scroll'), log: $('chat-log'),
      buildRow: window.MineruChatHistoryRows.buildHistoryRow, afterInsert: afterHistoryInsert, onFatal: onFatal,
      isActive: function () { return state.active && !state.fatal && !state.olderChunksPending; },
      fallbackBeforeSeq: function () { const last = state.stream.lastSeq(); return last === null ? null : last + 1; },
    });
    state.bubbleActions = window.MineruChatBubbleActions.attach({
      scroller: $('chat-scroll'), input: $('chat-input'), copyText: R().copyText,
    });
    // Swipe left on the list to see message times (they are not drawn under bubbles).
    state.timeReveal = window.MineruChatTimeReveal.attach({
      scroller: $('chat-scroll'), thread: $('chat-log').parentNode, layers: [$('chat-log'), $('chat-pending')],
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

  // sw_update.js reloads into a new build on its own only when nothing would be lost or yanked:
  // no draft, nothing sending, no attachment chip, no voice note being recorded, no keyboard up
  // in the composer, and (with the chat open) the reader at the newest message.
  function isIdleForReload() {
    if (!state.initialized) return true;
    if (!state.composer.isEmpty() || state.outbox.inFlight()) return false;
    if (state.media && (state.media.attachments.count() || state.media.isRecording())) return false;
    const focused = document.activeElement;
    if (focused && (focused === $('chat-input') || focused === $('chat-pass'))) return false;
    return !state.active || state.viewport.isNearBottom();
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
    state.history.check();   // [origin hook] a page fetched while away goes in now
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
    state.timeReveal.reset();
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
