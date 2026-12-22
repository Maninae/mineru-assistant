/*
 * Chat tab coordinator: owns the chat view's state and wires the helpers.
 *
 *   chat_stream.js    tail + SSE + catch-up; hands over each event once, in seq order
 *   chat_outbox.js    optimistic sends with retry, keyed by client_msg_id
 *   chat_render.js    row DOM (bubbles, status line, notices, day separators)
 *   chat_composer.js  text / passphrase field and the Send-or-Stop button
 *   chat_viewport.js  iOS keyboard sync and bottom anchoring
 *   chat_banner.js    the notifications banner
 *   chat_presence.js  the visible-heartbeat POSTs
 *
 * State lives here: the live turns (typing indicator + Stop), the lock mode
 * (latest event carrying meta.lock), the optimistic rows, row grouping.
 * Event meanings are pinned in the phase-2 contract (§2 table, §11).
 *
 * DOM: `#chat-log` holds confirmed rows in seq order; `#chat-pending` holds
 * optimistic owner rows until their user_msg echo moves them into the log.
 * An owner row shows Sending… / Retry until its own POST returns 200, even
 * after the echo moved it (the echo alone does not prove it reached the agent).
 */
(function () {
  'use strict';

  const R = () => window.MineruChatRender;
  const GROUP_WINDOW_SECONDS = 120;
  // A turn with no event for this long is treated as over (guards a lost turn_end).
  const STALE_TURN_SECONDS = 15 * 60;
  const UNLOCK_HINT_TIMEOUT_MS = 20000;

  const state = {
    initialized: false, active: false, fatal: null,
    stream: null, outbox: null, composer: null, viewport: null,
    turns: new Map(),          // turn_id -> {lastTs, ended, statusEl}
    ownerRows: new Map(),      // client_msg_id -> row, until echoed AND its POST returned 200
    echoed: new Set(),         // client_msg_ids whose user_msg echo is already in the log
    locked: false,
    last: { dayKey: null, side: null, ts: 0, row: null },
    presence: null, typingRow: null, unlockTimer: null, lastAppended: null,
  };

  // Chat chrome nodes are captured once in init(), before any bubble exists, so a
  // later lookup can never resolve to an element injected inside rendered content.
  const CHROME_IDS = [
    'app-shell', 'chat-view', 'chat-conn', 'chat-banner', 'chat-scroll', 'chat-empty', 'chat-unavailable',
    'chat-log', 'chat-pending', 'chat-typing-slot', 'chat-jump', 'chat-composer', 'chat-input', 'chat-pass',
    'chat-send', 'chat-hint',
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
      case 'user_msg': {
        const id = meta.client_msg_id;
        let row = id ? state.ownerRows.get(id) : null;
        if (row) {
          // The echo only places the row in the log. A log append can succeed while the spool
          // write fails (500), so the message settles only on its own POST's 200.
          state.echoed.add(id);
          if (!state.outbox.has(id)) settleOwnerRow(id);
        } else {
          row = R().buildOwnerRow(event.body || '', ts);
        }
        appendRow(row, ts, 'owner');
        return true;
      }
      case 'bubble_final':
        appendRow(R().buildAssistantRow(event.body || '', ts), ts, 'assistant');
        if (event.turn_id) turnFor(event.turn_id, ts);
        if (meta.lock === 'unlocked') setLocked(false, { verdict: true });
        return true;
      case 'delivery':
        if (event.body) appendRow(R().buildAssistantRow(event.body, ts), ts, 'assistant');
        return !!event.body;
      case 'notice': {
        // A lock-state notice may carry no body: it changes the mode and draws nothing.
        const text = typeof event.body === 'string' ? event.body.trim() : '';
        if (text) appendRow(R().buildNoticeRow(event.body, meta.level), ts, null);
        if (meta.lock === 'locked' || meta.lock === 'unlocked') setLocked(meta.lock === 'locked', { verdict: true });
        return !!text;
      }
      case 'media':
        appendRow(R().buildNoticeRow('An attachment arrived (open Telegram to see it).', 'info'), ts, null);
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

  function turnIsLive() {
    const now = Date.now() / 1000;
    let live = false;
    state.turns.forEach(function (turn, key) {
      if (turn.ended || now - turn.lastTs > STALE_TURN_SECONDS) {
        if (turn.ended && key !== 'none') state.turns.delete(key);
        return;
      }
      if (key !== 'none') live = true;
    });
    return live;
  }

  function refreshTurnUi() {
    const live = turnIsLive();
    if (live && !state.typingRow) {
      state.typingRow = R().buildTypingRow();
      $('chat-typing-slot').appendChild(state.typingRow);
    } else if (!live && state.typingRow) {
      state.typingRow.remove();
      state.typingRow = null;
    }
    state.composer.setTurnActive(live);
  }

  function onStreamEvents(events, options) {
    const wasNearBottom = state.viewport.isNearBottom();
    let added = false;
    events.forEach(function (event) { if (applyEvent(event)) added = true; });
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
  function setLocked(locked, options) {
    const verdict = !!(options && options.verdict);
    if (state.locked === locked && !verdict) return;
    state.locked = locked;
    window.clearTimeout(state.unlockTimer);
    state.composer.setLocked(locked);
    state.composer.showHint('');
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
    const id = window.MineruChatOutbox.newClientMsgId();
    const row = R().buildOwnerRow(text, Date.now() / 1000);
    state.ownerRows.set(id, row);
    $('chat-pending').appendChild(row);
    $('chat-empty').hidden = true;
    state.viewport.pinToBottom();
    state.outbox.send('/api/chat/send', { client_msg_id: id, text: text });
  }

  function settleOwnerRow(id) {
    const row = state.ownerRows.get(id);
    if (row) R().setOwnerRowState(row, '');
    state.ownerRows.delete(id);
    state.echoed.delete(id);
  }

  function onOutboxState(id, sendState, entry) {
    const row = state.ownerRows.get(id);
    if (!row) return;
    if (sendState === 'sent') {
      // 200: delivered. Settle now if the echo is already in the log, else on the echo.
      if (state.echoed.has(id)) settleOwnerRow(id); else R().setOwnerRowState(row, '');
      return;
    }
    if (sendState === 'locked') {
      // 423: the session is locked. The text goes back to the composer as a draft (never resent,
      // never into the passphrase field); the composer switches to lock mode.
      state.ownerRows.delete(id);
      state.echoed.delete(id);
      row.remove();
      state.composer.restoreDraft(entry.body.text);
      setLocked(true);
      state.composer.showHint('Locked. Your message is kept as a draft until you unlock.');
      return;
    }
    R().setOwnerRowState(row, sendState, function () { state.outbox.retry(id); });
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
    }, { onSend: sendText, onUnlock: unlock, onStop: stopTurn });
    state.viewport = window.MineruChatViewport.attach($('chat-view'), state.composer.fields, $('chat-scroll'));
    state.outbox = window.MineruChatOutbox.create({ onState: onOutboxState, onFatal: onFatal });
    state.stream = window.MineruChatStream.create({
      onEvents: onStreamEvents, onConnection: onConnection, onFatal: onFatal,
      onLock: function (lock) { setLocked(lock === 'locked'); },
    });
    $('chat-jump').addEventListener('click', function () {
      $('chat-jump').hidden = true;
      $('chat-scroll').scrollTo({ top: $('chat-scroll').scrollHeight, behavior: 'smooth' });
    });
    $('chat-scroll').addEventListener('scroll', function () {
      if (state.viewport.isNearBottom()) $('chat-jump').hidden = true;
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
    if (state.active) return;
    state.active = true;
    if (state.fatal) return;
    state.stream.start();
    startPresence();
    window.MineruChatBanner.refresh($('chat-banner'));
    state.viewport.pinToBottom();
    state.composer.focusIfDesktop();
  }

  function leave() {
    if (!state.active) return;
    state.active = false;
    $('app-shell').classList.remove('chat-active');
    document.documentElement.classList.remove('chat-open');
    $('chat-view').hidden = true;
    if (document.activeElement && $('chat-view').contains(document.activeElement)) document.activeElement.blur();
    state.viewport.reset();
    if (state.fatal) return;
    state.stream.stop();
    stopPresence();
  }

  window.MineruChat = { enter, leave };
})();
