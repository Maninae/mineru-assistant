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
 *   row shows "Not sent · Retry"; `meta.delivered` clears that. A message from
 *   history (a reload, another device) is resent ONLY by a tap on Retry, with
 *   its ORIGINAL id (contract 16); the server spools the text it logged.
 * - Automatic retry is only for messages this page sent, and only while they
 *   are under 2 minutes old (the outbox's backoff, and rearm() after an unlock).
 * - 423 on a message already in the transcript keeps its row ("Not sent · Retry");
 *   rearm() resends it once unlocked if it is still under 2 minutes old.
 * - [media hook] sendText(text, attachments): `attachments` are the tray's records; the
 *   body carries their media_ids (every resend too), the row is built by
 *   chat_media_render.js. A 423 before the log hands the records back to the tray
 *   (deps.restoreAttachments) along with the caption draft.
 */
(function () {
  'use strict';

  const R = () => window.MineruChatRender;
  const SEND_PATH = '/api/chat/send';
  const CLIENT_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

  function isClientId(value) {
    return typeof value === 'string' && CLIENT_ID_PATTERN.test(value);
  }

  // deps: {pendingEl, isLocked(), onLocked(hint), restoreDraft(text), restoreAttachments(records)?}
  function create(deps) {
    const ownerRows = new Map();   // client_msg_id -> row, until echoed AND its POST returned 200
    const echoed = new Set();      // ids whose user_msg echo is already in the log
    const logRows = new Map();     // id -> {row, text, ts, attachmentIds} for every owner row in the log
    const undelivered = new Set(); // ids whose latest state is "the agent does not have it"
    const sentHere = new Map();    // id -> ms when this page first sent it (the only auto-retry candidates)
    const awaitingUnlock = new Set(); // ids this page sent that got a 423 after reaching the log
    let draft = null;              // {id, text}: the draft restored after a 423
    const localAttachments = new Map(); // id -> tray records of a message this page sent (media hook)
    let outbox = null;

    function attachOutbox(chatOutbox) { outbox = chatOutbox; }

    function settle(id) {
      const row = ownerRows.get(id);
      if (row) R().setOwnerRowState(row, '');
      ownerRows.delete(id);
      echoed.delete(id);
    }

    // An explicit tap, or an in-page auto retry (rearm). An id from history keeps its old
    // first-sent time, so the outbox gives it one attempt and no automatic retries.
    function resend(id) {
      const known = logRows.get(id);
      if (!known) return;
      awaitingUnlock.delete(id);
      if (outbox.has(id)) { outbox.retry(id); return; }
      ownerRows.set(id, known.row);
      echoed.add(id);
      outbox.send(SEND_PATH, sendBody(id, known.text, known.attachmentIds),
        { firstSentAt: sentHere.get(id) || known.ts * 1000 });
    }

    function showNotSent(id) {
      const known = logRows.get(id);
      if (known && !outbox.has(id)) R().setOwnerRowState(known.row, 'failed', function () { resend(id); });
    }

    // [media hook] attachments ride as their media_ids; text may then be "".
    function sendBody(id, text, attachmentIds) {
      const body = { client_msg_id: id, text: text };
      if (attachmentIds && attachmentIds.length) body.attachments = attachmentIds;
      return body;
    }

    function sendText(text, attachments) {
      const withMedia = !!(attachments && attachments.length);
      const reuse = !withMedia && draft && draft.text === text ? draft.id : null;
      draft = null;
      if (reuse && logRows.has(reuse)) { resend(reuse); return; }
      const id = reuse || window.MineruChatOutbox.newClientMsgId();
      const row = R().buildOwnerRow(text, Date.now() / 1000, withMedia ? attachments : null, id);
      ownerRows.set(id, row);
      if (withMedia) localAttachments.set(id, attachments);
      sentHere.set(id, Date.now());   // a fresh explicit send (a restored draft included)
      deps.pendingEl.appendChild(row);
      const ids = withMedia ? attachments.map(function (record) { return record.media_id; }) : null;
      outbox.send(SEND_PATH, sendBody(id, text, ids), { firstSentAt: sentHere.get(id) });
      return id;   // [media hook] the in-order send queue waits on this id
    }

    function rowForUserMsg(event, ts) {
      const id = (event.meta || {}).client_msg_id;
      let row = id ? ownerRows.get(id) : null;
      if (row) {
        echoed.add(id);
        if (!outbox.has(id)) settle(id);
      } else {
        row = R().buildOwnerRow(event.body || '', ts, (event.meta || {}).attachments, isClientId(id) ? id : null);
      }
      if (isClientId(id)) {
        const attachmentIds = Array.isArray((event.meta || {}).attachments)
          ? event.meta.attachments.map(function (item) { return item && item.media_id; }).filter(function (v) { return typeof v === 'string'; })
          : null;
        logRows.set(id, { row: row, text: event.body || '', ts: ts, attachmentIds: attachmentIds });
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

    // After an unlock: resend what this page sent that a 423 stopped, if still under 2 minutes old.
    function rearm() {
      if (deps.isLocked()) return;
      awaitingUnlock.forEach(function (id) {
        const sentAt = sentHere.get(id);
        if (!sentAt || Date.now() - sentAt >= outbox.AUTO_RETRY_MAX_AGE_MS) { awaitingUnlock.delete(id); return; }
        if (logRows.has(id) && !outbox.has(id)) resend(id);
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
          if (sentHere.has(id)) awaitingUnlock.add(id);
          deps.onLocked('Locked. Unlock, then the message is sent again (or tap Retry).');
          return;
        }
        // Never reached the log: back to the composer as a draft (never resent on its own,
        // never into the passphrase field). An unedited resend reuses this id.
        row.remove();
        const records = localAttachments.get(id);   // [media hook] the uploads go back to the tray
        if (records && deps.restoreAttachments) {
          deps.restoreAttachments(records);
          if (entry.body.text) deps.restoreDraft(entry.body.text);
          deps.onLocked('Locked. Your attachments are kept until you unlock.');
          return;
        }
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
