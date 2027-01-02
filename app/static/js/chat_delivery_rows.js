/*
 * Announcement rows: messages a script sent to the owner (`lib/outbound`), not part of any turn.
 *
 * Two events: `delivery` (text) and `media` with origin "delivery" (photo or video plus caption).
 * Live, cached and history rows all come from buildDeliveryRow(), so they look the same.
 *
 * - Callers append these rows with side null: a row with no side never groups with the reply bubbles
 *   around it (nor with another announcement, whose copy icon grouping would hide).
 * - Nothing here reads or writes turns, typing, lock, marks or the outbox. `turn_id` is ignored.
 * - Bodies are Markdown and go through the same sanitizer as replies. lib/outbound escapes plain and
 *   HTML input with backslashes, so Copy and Quote use readableText(), never the escaped source.
 * - Captions written before `meta.push` existed are plain text, and stay plain text.
 */
(function () {
  'use strict';

  const R = () => window.MineruChatRender;
  const M = () => window.MineruChatMediaRender;
  const DELIVERY_ORIGIN = 'delivery';
  // Code first, so what it holds stays as written; then a backslash escape; then <url>.
  const ESCAPED_MARKDOWN = /(```[\s\S]*?(?:```|$)|`[^`\n]+`)|\\([!-\/:-@\[-`{-~])|<((?:https?:\/\/|mailto:)[^\s<>]+)>/g;

  function isDeliveryEvent(event) {
    return event.type === 'delivery' || (event.type === 'media' && event.origin === DELIVERY_ORIGIN);
  }

  // The Markdown source without the escapes lib/outbound added (`\*` -> `*`, `<url>` -> `url`).
  function readableText(markdown) {
    return markdown.replace(ESCAPED_MARKDOWN, function (match, code, escaped, url) {
      return code || escaped || url;
    }).replace(/\u00a0/g, ' ').replace(/\u200b/g, '');
  }

  function buildTextRow(body, ts) {
    const copyText = readableText(body);
    // Markdown that marked cannot parse (deep `> ` nesting overflows its stack) shows as plain text.
    try { return R().buildAssistantRow(body, ts, copyText); } catch (_) { return R().buildPlainAssistantRow(copyText, ts); }
  }

  function buildMediaRow(event, body, ts) {
    const meta = event.meta && typeof event.meta === 'object' ? event.meta : {};
    if (!body || typeof meta.push !== 'boolean') return M().buildMediaEventRow(event, ts);
    let caption = null;
    try { caption = R().buildMarkdownBubble(body); } catch (_) { /* unparseable: the plain caption below */ }
    return M().buildMediaEventRow(event, ts, { text: readableText(body), bubble: caption });
  }

  /** The row for one delivery or delivered media event, or null when it has nothing to show. */
  function buildDeliveryRow(event, ts) {
    const body = typeof event.body === 'string' && event.body.trim() ? event.body : '';
    if (event.type === 'delivery' && !body) return null;
    const row = event.type === 'delivery' ? buildTextRow(body, ts) : buildMediaRow(event, body, ts);
    row.classList.add('announcement');
    row.dataset.origin = DELIVERY_ORIGIN;
    return row;
  }

  window.MineruChatDeliveryRows = { isDeliveryEvent, buildDeliveryRow, readableText };
})();
