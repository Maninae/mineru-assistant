/*
 * Event application for the chat tab: one log event becomes rows, turn updates, lock or ack changes.
 *
 * chat.js owns the state (rows grouping, the turn table, the replay flags) and passes it in;
 * this module only writes through it. applyAll() returns whether a visible row was added.
 *   - appendRow():  writes into state.logTarget (a fragment for older cached rows) or #chat-log,
 *                   adding day separators and grouping same-side rows within GROUP_WINDOW_SECONDS.
 *                   A live append (an SSE row: not replaying, no fragment) animates in via chat_appear.js.
 *   - sweepTurns(): drops ended turns, marks step lines live or settled, reports a live turn.
 *   - applyDeliveryState(): only the owner-state side of events (delivery markers, transcripts,
 *                   acks), in log order. The cache boot runs it over the older cached part BEFORE the
 *                   newer first paint, and sets state.olderReplay while drawing that part later, so an
 *                   older marker or ack can never land after a newer one (chat_boot.js).
 *   - [origin hook] Telegram-origin events (`origin: "telegram"`) go to chat_origin_rows.js: rows only,
 *                   never turns, lock mode, delivery markers, acks or transcripts. `origin: "import"`
 *                   draws nothing here (imported rows come only from GET /api/chat/history).
 *   - Announcements from scripts (`delivery`, and `media` with origin "delivery") go to
 *                   chat_delivery_rows.js: one ungrouped row each, never any state.
 *                   Every row gets dataset.ts / dataset.side so chat_history.js can insert by time.
 *
 * ctx: {state, node(id), applyLockEvent(locked)}
 */
(function () {
  'use strict';

  const R = () => window.MineruChatRender;
  const Marks = () => window.MineruChatAckMarks;
  const Appear = () => window.MineruChatAppear;
  const GROUP_WINDOW_SECONDS = 120;
  // A turn with no event for this long is treated as over (guards a lost turn_end).
  const STALE_TURN_SECONDS = 15 * 60;

  function create(ctx) {
    const state = ctx.state;
    const $ = ctx.node;
    const applyLockEvent = ctx.applyLockEvent;

    function appendRow(row, ts, side) {
      const log = state.logTarget || $('chat-log');
      // Bulk renders stay instant (cache, older chunks, the tail, catch-ups): only live rows move.
      const live = !state.replaying && !state.logTarget;
      if (live) Appear().prepare();
      const dayKey = R().dayKey(ts || Date.now() / 1000);
      if (dayKey !== state.last.dayKey) {
        const separator = R().buildDaySeparator(ts || Date.now() / 1000);
        log.appendChild(separator);
        if (live) Appear().rise(separator);
        state.last = { dayKey: dayKey, side: null, ts: 0, row: null };
      }
      const prev = state.last;
      if (side && prev.side === side && prev.row && ts - prev.ts < GROUP_WINDOW_SECONDS) {
        prev.row.classList.add('grouped');
      }
      row.dataset.ts = String(ts);   // [origin hook] chat_history.js inserts and regroups by these
      row.dataset.side = side || '';
      log.appendChild(row);
      if (live) Appear().rise(row);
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

    // Delivery markers, transcripts and acks of one event (the owner-state part, no rows).
    function applyOwnerState(event) {
      if (event.origin === 'telegram' || event.origin === 'import') return;   // [origin hook] never web send state
      const meta = event.meta || {};
      if (event.type === 'notice') {
        state.owner.applyMarker(meta);
        window.MineruChatMediaRender.applyDeliveryMarker(meta);   // media hook: "Transcribing…" only while delivered
        if (meta.transcript) window.MineruChatMediaRender.applyTranscript(meta.transcript);   // media hook
      } else if (event.type === 'ack') {
        Marks().applyAck(meta, { instant: state.replaying });
      }
    }

    // [origin hook] Read state.mirroredStatus per call: the older cached replay swaps in a throwaway map.
    function applyMirroredEvent(event, ts) {
      return window.MineruChatOriginRows.applyMirroredEvent(event, ts, {
        appendRow: appendRow, lastAppended: function () { return state.lastAppended; }, statusGroups: state.mirroredStatus,
      });
    }

    // A script's announcement: one row and nothing else (no turn, lock, marker or ack, whatever it carries).
    function applyDeliveryEvent(event, ts) {
      const row = window.MineruChatDeliveryRows.buildDeliveryRow(event, ts);
      if (row) appendRow(row, ts, null);
      return !!row;
    }

    function applyEvent(event) {
      const meta = event.meta || {};
      const ts = event.ts || Date.now() / 1000;
      if (event.origin === 'telegram') return applyMirroredEvent(event, ts);   // [origin hook]
      if (event.origin === 'import') return false;   // [origin hook] imported rows come only from history
      if (window.MineruChatDeliveryRows.isDeliveryEvent(event)) return applyDeliveryEvent(event, ts);
      switch (event.type) {
        case 'user_msg':
          // Measure before rowForUserMsg: replacing a restored row removes one first.
          if (!state.replaying && !state.logTarget) Appear().prepare();
          appendRow(state.owner.rowForUserMsg(event, ts), ts, 'owner');
          return true;
        case 'bubble_final':
          appendRow(R().buildAssistantRow(event.body || '', ts), ts, 'assistant');
          if (event.turn_id) turnFor(event.turn_id, ts);
          if (meta.lock === 'unlocked') applyLockEvent(false);
          return true;
        case 'notice': {
          // A lock-state or delivery-marker notice may carry no body: it draws nothing.
          const text = typeof event.body === 'string' ? event.body.trim() : '';
          if (!state.olderReplay) applyOwnerState(event);
          if (text) appendRow(R().buildNoticeRow(event.body, meta.level), ts, null);
          if (meta.lock === 'locked' || meta.lock === 'unlocked') applyLockEvent(meta.lock === 'locked');
          return !!text;
        }
        case 'media':   // media hook: a photo or video that is not a script's announcement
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
          if (!state.olderReplay) applyOwnerState(event);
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

    function applyDeliveryState(events) {
      events.forEach(function (event) {
        try { applyOwnerState(event); } catch (_) { /* skipped, like applyAll */ }
      });
    }

    return { applyAll, sweepTurns, applyDeliveryState };
  }

  window.MineruChatEvents = { create };
})();
