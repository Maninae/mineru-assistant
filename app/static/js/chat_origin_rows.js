/*
 * Rows for events that did not come from this web chat: Telegram traffic the daemon mirrors
 * into the log (`origin: "telegram"`) and Telegram transcript rows imported once into the
 * history store (`origin: "import"`, only ever returned by GET /api/chat/history).
 *
 * - Read-only rows: no delivery state, no Retry, never registered with chat_owner_rows.js or
 *   the outbox. Long-press Copy / Quote still work (Quote only writes the composer).
 * - Every string goes in via textContent; mirrored assistant markdown only through
 *   MineruApi.renderMarkdownSafe (DOMPurify), via MineruChatRender.buildAssistantRow.
 * - Imported assistant rows are PLAIN TEXT (pre-wrap, no markdown, no links): a line inside a
 *   pasted owner message can forge an assistant entry in a transcript, and marked's cost on
 *   hostile bodies (16 KiB of `[a](`) can freeze the tab.
 * - Mirrored attachments may carry `media_id: null` (only photos are copied; a failed copy
 *   is null too): photo -> a quiet "Photo" tile (never "Expired"), voice -> a chip with the
 *   duration and no player, document -> the normal chip, video -> a "Video" chip. A mirrored
 *   voice row shows `meta.transcript` inline under it.
 * - Labels: a small muted "Telegram" / "Imported" under the time in the row's stamp
 *   (`.chat-origin-label`, revealed with the time by the swipe-left drag). Every mirrored owner
 *   row has it; assistant rows only on the first bubble of a mirrored turn (refreshAssistantLabel).
 *
 * Rows carry dataset.ts / side / origin / turn so chat_history.js can insert and regroup by time.
 */
(function () {
  'use strict';

  const R = () => window.MineruChatRender;
  const M = () => window.MineruChatMediaRender;
  const MEDIA_ID_PATTERN = /^[0-9a-f]{24}$/;
  const KINDS = ['photo', 'voice', 'video', 'document'];
  const GROUP_WINDOW_SECONDS = 120;   // same window chat.js groups rows by
  // Short words: they share the ~60 px reveal with the time. VoiceOver hears "via Telegram".
  const LABEL_TELEGRAM = 'Telegram';
  const LABEL_TELEGRAM_SPOKEN_PREFIX = 'via ';
  const LABEL_IMPORTED = 'Imported';
  const MEDIA_KIND_LABELS = { photo: 'Photo', voice: 'Voice note', video: 'Video', document: 'Document' };

  function el(tag, className, text) { return R().el(tag, className, text); }

  function positiveOrNull(value) {
    return typeof value === 'number' && isFinite(value) && value > 0 ? value : null;
  }

  // Mirrored attachment entries: kind from the fixed set; media_id kept only when well formed.
  function normalizeMirroredAttachments(list) {
    if (!Array.isArray(list)) return [];
    return list.filter(function (item) {
      return item && typeof item === 'object' && KINDS.indexOf(item.kind) !== -1;
    }).slice(0, 10).map(function (item) {
      return {
        media_id: typeof item.media_id === 'string' && MEDIA_ID_PATTERN.test(item.media_id) ? item.media_id : null,
        kind: item.kind,
        size: positiveOrNull(item.size),
        width: positiveOrNull(item.width),
        height: positiveOrNull(item.height),
        duration_s: positiveOrNull(item.duration_s),
        name: typeof item.name === 'string' ? item.name : null,
      };
    });
  }

  function stampRow(row, event, side) {
    const ts = typeof event.ts === 'number' && isFinite(event.ts) ? event.ts : Date.now() / 1000;
    row.dataset.ts = String(ts);
    row.dataset.side = side || '';
    row.dataset.origin = event.origin === 'import' ? 'import' : 'telegram';
    row.dataset.turn = typeof event.turn_id === 'string' ? event.turn_id : '';
    return ts;
  }

  // Label in the row's stamp, under the time (both revealed by the swipe-left drag).
  function addOriginLabel(row, text, spokenPrefix) {
    const stamp = R().attachStamp(row, Number(row.dataset.ts) || 0);
    const label = el('span', 'chat-origin-label');
    if (spokenPrefix) label.appendChild(el('span', 'chat-sr-only', spokenPrefix));
    label.appendChild(document.createTextNode(text));
    stamp.appendChild(label);
    return label;
  }

  // ---- mirrored attachments --------------------------------------------------

  function buildPlaceholderTile() {
    const tile = el('div', 'chat-photo-tile expired chat-photo-placeholder');
    tile.setAttribute('role', 'img');
    tile.setAttribute('aria-label', 'Photo sent in Telegram');
    const box = el('div', 'chat-media-expired');
    box.appendChild(el('span', 'chat-media-expired-label', 'Photo'));
    tile.appendChild(box);
    return tile;
  }

  // Stored photos use the normal grid (fetch queue, viewer); missing ones become quiet tiles
  // at the end (the viewer skips `.expired` tiles, so its index stays right).
  function buildMirroredPhotos(photos) {
    const stored = photos.filter(function (p) { return p.media_id; });
    const missing = photos.length - stored.length;
    const grid = stored.length ? M().buildPhotoGrid(stored)
      : el('div', 'chat-bubble chat-media-bubble chat-photo-grid');
    for (let i = 0; i < missing; i += 1) grid.appendChild(buildPlaceholderTile());
    grid.dataset.count = String(Math.min(photos.length, 10));
    if (!stored.length) {
      grid.classList.add('all-missing');   // nothing to look at: a compact tile, not a full-width gray block
      if (photos.length === 1) grid.firstChild.style.aspectRatio = String(4 / 3);
    }
    return grid;
  }

  function buildChip(icon, title, detail) {
    const bubble = el('div', 'chat-bubble owner-bubble chat-doc chat-origin-chip');
    bubble.appendChild(el('span', 'chat-doc-icon', icon));
    const text = el('span', 'chat-doc-text');
    text.appendChild(el('span', 'chat-doc-name', title));
    if (detail) text.appendChild(el('span', 'chat-doc-size', detail));
    bubble.appendChild(text);
    return bubble;
  }

  function buildTranscript(transcript) {
    const slot = el('div', 'chat-transcript');
    slot.setAttribute('aria-label', 'Transcript');
    const text = transcript && typeof transcript.text === 'string' ? transcript.text.replace(/\s+/g, ' ').trim() : '';
    if (text) {
      slot.textContent = text;
    } else if (transcript && (transcript.failed === true || transcript.text === null)) {
      slot.textContent = 'Couldn\u2019t transcribe';
      slot.classList.add('failed');
    } else {
      return null;
    }
    return slot;
  }

  // ---- rows -------------------------------------------------------------------

  // A mirrored owner message: text, or attachments plus caption. Null when there is nothing to show.
  function buildMirroredOwnerRow(event) {
    const meta = event.meta && typeof event.meta === 'object' ? event.meta : {};
    const text = typeof event.body === 'string' ? event.body : '';
    const attachments = normalizeMirroredAttachments(meta.attachments);
    let row;
    if (!attachments.length) {
      if (!text.trim()) return null;
      row = R().buildOwnerRow(text, 0, null, null);
    } else {
      row = el('div', 'chat-row owner has-media');
      const kind = attachments[0].kind;
      const fmt = window.MineruChatMediaTray;
      const caption = text.trim() ? text : '';
      let captionBubble = null;
      if (caption) {
        captionBubble = el('div', 'chat-bubble owner-bubble chat-caption');
        captionBubble.textContent = caption;
      }
      if (kind === 'photo') {
        const photos = attachments.filter(function (a) { return a.kind === 'photo'; });
        const grid = buildMirroredPhotos(photos);
        M().setMediaActionSources(grid, photos.length > 1 ? photos.length + ' photos' : 'Photo', caption);
        row.appendChild(M().buildMediaCard('owner', grid, captionBubble));
        captionBubble = null;   // inside the card now
      } else if (kind === 'voice') {
        const item = attachments[0];
        const chip = buildChip('\uD83C\uDF99\uFE0F', 'Voice message', item.duration_s ? fmt.formatDuration(item.duration_s) : '');
        chip.classList.add('chat-voice-chip');
        row.appendChild(chip);
        const slot = buildTranscript(meta.transcript);
        const transcriptText = slot && !slot.classList.contains('failed') ? slot.textContent : '';
        chip.mineruSelectable = false;
        chip.mineruCopySource = transcriptText;
        chip.mineruQuoteSource = transcriptText ? 'Voice message: ' + transcriptText : 'Voice message';
        if (slot) {
          row.appendChild(slot);
          if (!slot.classList.contains('failed')) row.appendChild(M().buildTranscriptToggle(slot));
        }
      } else if (kind === 'document') {
        const item = attachments[0];
        row.appendChild(M().buildDocument(item));
      } else {
        const item = attachments[0];
        const chip = buildChip('\uD83C\uDFAC', 'Video', item.duration_s ? fmt.formatDuration(item.duration_s) : '');
        M().setMediaActionSources(chip, 'Video', caption);
        row.appendChild(chip);
      }
      if (captionBubble) row.appendChild(captionBubble);
      row.appendChild(R().buildMeta());
    }
    const ts = stampRow(row, event, 'owner');
    setTime(row, ts);
    addOriginLabel(row, LABEL_TELEGRAM, LABEL_TELEGRAM_SPOKEN_PREFIX);
    return row;
  }

  function setTime(row, ts) {
    R().attachStamp(row, ts);
  }

  // A mirrored reply bubble. Its label starts visible; refreshAssistantLabel decides.
  function buildMirroredAssistantRow(event) {
    const body = typeof event.body === 'string' ? event.body : '';
    let row;
    // Markdown that marked cannot parse (deep `> ` nesting overflows its stack) shows as plain text.
    try { row = R().buildAssistantRow(body, event.ts); } catch (_) { row = R().buildPlainAssistantRow(body, event.ts); }
    stampRow(row, event, 'assistant');
    addOriginLabel(row, LABEL_TELEGRAM, LABEL_TELEGRAM_SPOKEN_PREFIX);
    return row;
  }

  function buildMirroredNoticeRow(event) {
    const text = typeof event.body === 'string' ? event.body.trim() : '';
    if (!text) return null;
    const level = event.meta && event.meta.level === 'warning' ? 'warning' : 'info';
    const row = R().buildNoticeRow(event.body, level);
    stampRow(row, event, '');
    return row;
  }

  // The nearest earlier chat row (skips day separators, notices and step lines).
  function previousChatRow(row) {
    let node = row.previousElementSibling;
    while (node && !node.classList.contains('chat-row')) node = node.previousElementSibling;
    return node;
  }

  // First assistant bubble of a mirrored turn keeps the label; later bubbles of that turn hide it.
  function refreshAssistantLabel(row) {
    const label = row.querySelector('.chat-origin-label');
    if (!label || row.dataset.origin !== 'telegram' || row.dataset.side !== 'assistant') return;
    const prev = previousChatRow(row);
    let continues = false;
    if (prev && prev.dataset.origin === 'telegram' && prev.dataset.side === 'assistant') {
      if (row.dataset.turn) continues = prev.dataset.turn === row.dataset.turn;
      else continues = !prev.dataset.turn && Number(row.dataset.ts) - Number(prev.dataset.ts) < GROUP_WINDOW_SECONDS;
    }
    label.hidden = continues;
  }

  // An imported transcript row: owner or assistant text (plain, never markdown), a media chip, "Imported".
  // Null when the entry has neither text nor a media kind.
  function buildImportedRow(event) {
    const meta = event.meta && typeof event.meta === 'object' ? event.meta : {};
    const body = typeof event.body === 'string' ? event.body : '';
    const owner = event.type === 'user_msg';
    const chipLabel = typeof meta.media_kind === 'string' ? MEDIA_KIND_LABELS[meta.media_kind] : null;
    if (!body.trim() && !chipLabel) return null;   // nothing to show
    let row;
    if (owner) {
      row = el('div', 'chat-row owner');
      if (chipLabel) row.appendChild(el('span', 'chat-import-chip', chipLabel));
      if (body || !chipLabel) {
        const bubble = el('div', 'chat-bubble owner-bubble');
        bubble.textContent = body;
        bubble.mineruCopySource = body;
        row.appendChild(bubble);
      }
      row.appendChild(R().buildMeta());
    } else {
      row = R().buildPlainAssistantRow(body, event.ts);   // plain text: a transcript line can forge an entry
      if (chipLabel) row.insertBefore(el('span', 'chat-import-chip', chipLabel), row.firstChild);
    }
    row.classList.add('imported');
    const ts = stampRow(row, event, owner ? 'owner' : 'assistant');
    setTime(row, ts);
    if (typeof event.hid === 'string') row.dataset.hid = event.hid;
    addOriginLabel(row, LABEL_IMPORTED, false);
    return row;
  }

  // A live Telegram-origin event from the stream. ctx: {appendRow(row, ts, side), lastAppended(),
  // statusGroups (Map turn_id -> group)}. Returns whether a visible row was added. Never touches
  // turns: a mirrored step group is never marked live, and nothing here starts or ends a web turn.
  function applyMirroredEvent(event, ts, ctx) {
    switch (event.type) {
      case 'user_msg': {
        const row = buildMirroredOwnerRow(event);
        if (row) ctx.appendRow(row, ts, 'owner');
        return !!row;
      }
      case 'bubble_final': {
        const row = buildMirroredAssistantRow(event);
        ctx.appendRow(row, ts, 'assistant');
        refreshAssistantLabel(row);
        return true;
      }
      case 'notice': {
        const row = buildMirroredNoticeRow(event);
        if (row) ctx.appendRow(row, ts, null);
        return !!row;
      }
      case 'status': {
        const toolLines = R().toolLinesOnly((event.meta || {}).lines);
        if (!toolLines.length) return false;
        const key = typeof event.turn_id === 'string' ? event.turn_id : null;
        let group = key ? ctx.statusGroups.get(key) : null;
        const last = ctx.lastAppended();
        if (!key && last && last.mineruMirroredStatus) group = last;
        if (!group || !group.isConnected) {
          group = R().buildStatusGroup();
          group.mineruMirroredStatus = true;
          group.dataset.origin = 'telegram';
          ctx.appendRow(group, ts, null);
          if (key) ctx.statusGroups.set(key, group);
        }
        R().appendStatusLines(group, toolLines);
        return false;
      }
      default:
        return false;   // turn_start / turn_end / typing / ack are never mirrored; ignored if they appear
    }
  }

  window.MineruChatOriginRows = {
    buildMirroredOwnerRow, buildMirroredAssistantRow, buildMirroredNoticeRow, buildImportedRow,
    refreshAssistantLabel, normalizeMirroredAttachments, applyMirroredEvent,
  };
})();
