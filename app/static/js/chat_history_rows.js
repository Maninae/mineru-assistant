/*
 * One DOM row for an item of GET /api/chat/history (live log events and imported store rows).
 *
 * Stateless, and deliberately inert: a history row never moves the live turns, the lock mode,
 * owner send state or delivery markers (the route never returns markers, lock-only notices or
 * ephemeral types anyway). The one shared effect is a web voice transcript (`meta.transcript`
 * on a notice), which is handed to chat_media_render.js so an older voice row shows its text.
 *
 * Returns an element carrying dataset.ts / dataset.side, or null when the item draws nothing.
 */
(function () {
  'use strict';

  const R = () => window.MineruChatRender;
  const CLIENT_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;
  const HID_PATTERN = /^[0-9a-f]{24}$/;

  // Markdown that marked cannot parse (deep `> ` nesting overflows its stack) shows as plain text
  // rather than leaving a gap in history.
  function assistantRow(body, ts) {
    try { return R().buildAssistantRow(body, ts); } catch (_) { return R().buildPlainAssistantRow(body, ts); }
  }

  function buildWebRow(event, meta, ts) {
    if (window.MineruChatDeliveryRows.isDeliveryEvent(event)) {
      return { side: '', row: window.MineruChatDeliveryRows.buildDeliveryRow(event, ts) };
    }
    switch (event.type) {
      case 'user_msg': {
        const id = meta.client_msg_id;
        return { side: 'owner', row: R().buildOwnerRow(typeof event.body === 'string' ? event.body : '', ts,
          meta.attachments, typeof id === 'string' && CLIENT_ID_PATTERN.test(id) ? id : null) };
      }
      case 'bubble_final':
        return { side: 'assistant', row: assistantRow(typeof event.body === 'string' ? event.body : '', ts) };
      case 'notice': {
        if (meta.transcript) window.MineruChatMediaRender.applyTranscript(meta.transcript);
        const text = typeof event.body === 'string' ? event.body.trim() : '';
        return text ? { side: '', row: R().buildNoticeRow(event.body, meta.level) } : null;
      }
      case 'media':
        return { side: 'assistant', row: window.MineruChatMediaRender.buildMediaEventRow(event, ts) };
      default:
        return null;
    }
  }

  function buildHistoryRow(event) {
    const O = window.MineruChatOriginRows;
    const meta = event.meta && typeof event.meta === 'object' ? event.meta : {};
    if (event.origin === 'import') {
      // Only the store's rows (a hid, never a seq) are imported; a live event claiming the origin draws nothing.
      if ('seq' in event || typeof event.hid !== 'string' || !HID_PATTERN.test(event.hid)) return null;
      return event.type === 'user_msg' || event.type === 'bubble_final' ? O.buildImportedRow(event) : null;
    }
    if (event.origin === 'telegram') {
      if (event.type === 'user_msg') return O.buildMirroredOwnerRow(event);
      if (event.type === 'bubble_final') return O.buildMirroredAssistantRow(event);
      if (event.type === 'notice') return O.buildMirroredNoticeRow(event);
      return null;
    }
    const built = buildWebRow(event, meta, event.ts);
    if (!built || !built.row) return null;
    built.row.dataset.ts = String(event.ts);
    built.row.dataset.side = built.side;
    return built.row;
  }

  window.MineruChatHistoryRows = { buildHistoryRow };
})();
