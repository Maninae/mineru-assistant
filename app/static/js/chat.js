/*
 * Chat tab coordinator: owns the chat view's state and wires the helpers.
 *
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
 *   chat_origin_rows.js  [origin hook] rows mirrored from Telegram (origin "telegram") and imported ones
 *   chat_history.js      [origin hook] "Load older": pages older history in above the tail
 *
 * [origin hook] Telegram-origin events (applyMirroredEvent) never touch state.turns, the lock
 * mode, delivery markers or transcripts: they never start typing / the working line, never end
 * a web turn, never show send state. Every log row carries dataset.ts / dataset.side so
 * chat_history.js can insert older rows by time and regroup the log.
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
    history: null, mirroredStatus: new Map(),   // [origin hook] turn_id -> step group of a mirrored turn
    initialBatch: false, initialBatchLock: null,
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
    const log = $('chat-log');
    const dayKey = R().dayKey(ts || Date.now() / 1000);
    if (dayKey !== state.last.dayKey) {
      log.appendChild(R().buildDaySeparator(ts || Date.now() / 1000));
      state.last = { dayKey: dayKey, side: null, ts: 0, row: null };
    }
    const prev = state.last;
    if (side && prev.side === side && prev.row && ts - prev.ts < GROUP_WINDOW_SECONDS) {
      prev.row.classList.add('grouped');
    }
    row.dataset.ts = String(ts);   // [origin hook] chat_history.js inserts and regroups by these
    row.dataset.side = side || '';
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

  // [origin hook] Telegram traffic mirrored into the log: rows only (chat_origin_rows.js), no turn,
  // lock or marker state.
  function applyMirroredEvent(event, ts) {
    return window.MineruChatOriginRows.applyMirroredEvent(event, ts, {
      appendRow: appendRow, lastAppended: function () { return state.lastAppended; }, statusGroups: state.mirroredStatus,
    });
  }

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

  function applyEvent(event) {
    const meta = event.meta || {};
    const ts = event.ts || Date.now() / 1000;
    if (event.origin === 'telegram') return applyMirroredEvent(event, ts);   // [origin hook]
    if (event.origin === 'import') return false;   // [origin hook] imported rows come only from history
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
      default:
        return false; // ack, bubble_delta: nothing to draw in Phase 2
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

  function onStreamEvents(events, options) {
    const wasNearBottom = state.viewport.isNearBottom();
    let added = false;
    state.initialBatch = !!options.initial;
    state.initialBatchLock = null;
    if (options.initial) state.history.reset();   // [origin hook] a tail reload starts history over
    events.forEach(function (event) {
      // One malformed event must not hide the rest of the batch.
      try {
        if (applyEvent(event)) added = true;
      } catch (_) { /* skipped */ }
    });
    state.initialBatch = false;
    if (state.initialBatchLock !== null) setLocked(state.initialBatchLock, { verdict: true });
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
  function setLocked(locked, options) {
    const verdict = !!(options && options.verdict);
    const changed = state.locked !== locked || !state.composer.lockKnown();   // the first report always reaches the composer
    if (!changed && !verdict) return;
    state.locked = locked;
    window.clearTimeout(state.unlockTimer);
    state.composer.setLocked(locked);
    state.media.setLocked(locked);   // media hook
    if (!changed) state.composer.showHint('');   // a same-mode verdict ends "Checking…"; a switch shows its own hint
    if (!locked) { state.owner.rearm(); state.media.rearm(); }
  }

  function onFatal(kind) {
    if (state.fatal) return;
    state.fatal = kind;
    if (kind === 'locked') {
      // Same place the gate sends any navigation: the lock screen.
      window.location.assign('/lock#chat');
      return;
    }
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

  function onConnection(connection) {
    const pill = $('chat-conn');
    pill.hidden = connection === 'live';
    pill.textContent = connection === 'offline' ? 'Offline · retrying' : 'Connecting…';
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
    state.owner = window.MineruChatOwnerRows.create({
      pendingEl: $('chat-pending'),
      isLocked: function () { return state.locked; },
      onLocked: onOwnerLocked,
      restoreDraft: function (text) { state.composer.restoreDraft(text); },
      restoreAttachments: function (records) { state.media.restore(records); },   // media hook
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
      isActive: function () { return state.active && !state.fatal; },
      fallbackBeforeSeq: function () { return (state.stream.lastSeq() || 0) + 1; },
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
    state.stream.start();
    startPresence();
    window.MineruChatBanner.refresh($('chat-banner'));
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

  window.MineruChat = { enter, leave, openOuterPane };
})();
