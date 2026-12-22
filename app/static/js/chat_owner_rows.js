/*
 * Owner messages in the chat tab: optimistic rows, their POSTs, and the delivery
 * markers (phase-2 contract section 15). chat.js owns the log; this owns which
 * owner row is in which state.
 *
 * - sendText(): an optimistic row in #chat-pending keyed by a new client_msg_id,
 *   or by the ORIGINAL id when the text is an unedited draft restored after a
 *   423 (so the server reuses its user_msg instead of a second transcript row).
 * - rowForUserMsg(): the user_msg echo moves the optimistic row into the log; a
 *   row settles only on its own POST's 200 (the echo alone proves nothing).
 * - applyMarker(): `meta.undelivered` names a user_msg the agent never got: its
 *   row shows "Not sent · Retry"; `meta.delivered` clears that.
 * - rearm(): after each event batch and on unlock, every undelivered message
 *   younger than AUTO_RESEND_MAX_AGE_SECONDS that no POST is handling is sent
 *   again with its ORIGINAL id and text (this is what survives a reload). Never
 *   while the session is locked.
 * - 423 on a message already in the transcript keeps its row ("Not sent · Retry",
 *   resent on unlock) instead of turning it back into a draft.
 */
(function () {
  'use strict';

  const R = () => window.MineruChatRender;
  const SEND_PATH = '/api/chat/send';
  const AUTO_RESEND_MAX_AGE_SECONDS = 24 * 3600;
  const CLIENT_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

  function isClientId(value) {
    return typeof value === 'string' && CLIENT_ID_PATTERN.test(value);
  }

  // deps: {pendingEl, isLocked(), onLocked(hint), restoreDraft(text)}
  function create(deps) {
    const ownerRows = new Map();   // client_msg_id -> row, until echoed AND its POST returned 200
    const echoed = new Set();      // ids whose user_msg echo is already in the log
    const logRows = new Map();     // id -> {row, text, ts} for every owner row in the log
    const undelivered = new Set(); // ids whose latest state is "the agent does not have it"
    let draft = null;              // {id, text}: the draft restored after a 423
    let outbox = null;

    function attachOutbox(chatOutbox) { outbox = chatOutbox; }

    function settle(id) {
      const row = ownerRows.get(id);
      if (row) R().setOwnerRowState(row, '');
      ownerRows.delete(id);
      echoed.delete(id);
    }

    function resend(id) {
      const known = logRows.get(id);
      if (!known) return;
      if (outbox.has(id)) { outbox.retry(id); return; }
      ownerRows.set(id, known.row);
      echoed.add(id);
      outbox.send(SEND_PATH, { client_msg_id: id, text: known.text });
    }

    function showNotSent(id) {
      const known = logRows.get(id);
      if (known && !outbox.has(id)) R().setOwnerRowState(known.row, 'failed', function () { resend(id); });
    }

    function sendText(text) {
      const reuse = draft && draft.text === text ? draft.id : null;
      draft = null;
      if (reuse && logRows.has(reuse)) { resend(reuse); return; }
      const id = reuse || window.MineruChatOutbox.newClientMsgId();
      const row = R().buildOwnerRow(text, Date.now() / 1000);
      ownerRows.set(id, row);
      deps.pendingEl.appendChild(row);
      outbox.send(SEND_PATH, { client_msg_id: id, text: text });
    }

    function rowForUserMsg(event, ts) {
      const id = (event.meta || {}).client_msg_id;
      let row = id ? ownerRows.get(id) : null;
      if (row) {
        echoed.add(id);
        if (!outbox.has(id)) settle(id);
      } else {
        row = R().buildOwnerRow(event.body || '', ts);
      }
      if (isClientId(id)) {
        logRows.set(id, { row: row, text: event.body || '', ts: ts });
        if (undelivered.has(id)) showNotSent(id);
      }
      return row;
    }

    function applyMarker(meta) {
      if (isClientId(meta.undelivered)) {
        undelivered.add(meta.undelivered);
        showNotSent(meta.undelivered);
      } else if (isClientId(meta.delivered)) {
        const id = meta.delivered;
        undelivered.delete(id);
        const known = logRows.get(id);
        if (known && !outbox.has(id)) {
          R().setOwnerRowState(known.row, '');
          ownerRows.delete(id);
          echoed.delete(id);
        }
      }
    }

    function rearm() {
      if (deps.isLocked()) return;
      const now = Date.now() / 1000;
      undelivered.forEach(function (id) {
        const known = logRows.get(id);
        if (known && !outbox.has(id) && now - known.ts < AUTO_RESEND_MAX_AGE_SECONDS) resend(id);
      });
    }

    function onOutboxState(id, sendState, entry) {
      const row = ownerRows.get(id);
      if (!row) return;
      if (sendState === 'sent') {
        // 200: delivered. Settle now if the echo is already in the log, else on the echo.
        undelivered.delete(id);
        if (echoed.has(id)) settle(id); else R().setOwnerRowState(row, '');
        return;
      }
      if (sendState === 'locked') {
        ownerRows.delete(id);
        echoed.delete(id);
        if (logRows.has(id)) {
          // Already in the transcript: keep the row, resend it (same id) once unlocked.
          undelivered.add(id);
          showNotSent(id);
          deps.onLocked('Locked. The message will be sent again once you unlock.');
          return;
        }
        // Never reached the log: back to the composer as a draft (never resent on its own,
        // never into the passphrase field). An unedited resend reuses this id.
        row.remove();
        draft = { id: id, text: entry.body.text };
        deps.restoreDraft(entry.body.text);
        deps.onLocked('Locked. Your message is kept as a draft until you unlock.');
        return;
      }
      R().setOwnerRowState(row, sendState, function () { outbox.retry(id); });
    }

    return { attachOutbox, sendText, rowForUserMsg, applyMarker, rearm, onOutboxState };
  }

  window.MineruChatOwnerRows = { create };
})();
