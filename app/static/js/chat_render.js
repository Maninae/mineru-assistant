/*
 * Chat rendering helpers: build the DOM for one chat row at a time.
 *
 * Stateless: every function takes what it needs and returns a node. The
 * coordinator (chat.js) owns ordering, grouping and the live turn state.
 *
 * - Owner text goes in via textContent only (never innerHTML).
 * - Assistant markdown goes through MineruApi.renderMarkdownSafe (DOMPurify),
 *   then workspace paths and images are fixed up (chat_links.js) and tables are
 *   wrapped so they scroll sideways inside the bubble.
 * - Status lines arrive as incremental batches (one `status` event per
 *   send_status call), so a turn's step block accumulates lines. The block is always
 *   open: one thin line per step (chat_step_lines.js), the running turn's last line pulses.
 * - Times are not on screen: each message row carries a `.chat-stamp` (time, plus the
 *   mirrored/imported origin) just past its right edge, revealed by the swipe-left
 *   drag (chat_time_reveal.js). The meta line under a bubble keeps only live state:
 *   delivery marks, "Not sent · Retry", and the copy icon on Mineru's replies.
 */
(function () {
  'use strict';

  const { renderMarkdownSafe, decorateReaderLinks } = window.MineruApi;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function dayKey(tsSeconds) {
    const d = new Date(tsSeconds * 1000);
    return d.getFullYear() + '-' + d.getMonth() + '-' + d.getDate();
  }

  function dayLabel(tsSeconds) {
    const date = new Date(tsSeconds * 1000);
    const today = new Date();
    const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
    if (dayKey(tsSeconds) === dayKey(today.getTime() / 1000)) return 'Today';
    if (dayKey(tsSeconds) === dayKey(yesterday.getTime() / 1000)) return 'Yesterday';
    const sameYear = date.getFullYear() === today.getFullYear();
    return date.toLocaleDateString(undefined, sameYear
      ? { weekday: 'long', month: 'short', day: 'numeric' }
      : { month: 'short', day: 'numeric', year: 'numeric' });
  }

  function clockTime(tsSeconds) {
    return new Date(tsSeconds * 1000).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  }

  function buildDaySeparator(tsSeconds) {
    const row = el('div', 'chat-day');
    row.setAttribute('role', 'separator');
    row.dataset.dayKey = dayKey(tsSeconds);
    row.appendChild(el('span', 'chat-day-label', dayLabel(tsSeconds)));
    return row;
  }

  // Clipboard API needs a secure context; the textarea fallback covers loopback HTTP.
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      const area = document.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', '');
      area.className = 'chat-copy-scratch';
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand && document.execCommand('copy');
      area.remove();
      if (ok) resolve(); else reject(new Error('copy failed'));
    });
  }

  // The meta line under a bubble: live state only (marks, Retry, copy). Times live in the stamp.
  function buildMeta() {
    return el('div', 'chat-meta');
  }

  // The time (and origin label) beside a message row, off screen until the swipe-left reveal.
  // Idempotent: callers that learn the time later (mirrored and imported rows) call it again.
  function attachStamp(row, tsSeconds) {
    let stamp = row.querySelector(':scope > .chat-stamp');
    if (!stamp) {
      stamp = el('div', 'chat-stamp');
      stamp.appendChild(el('time', 'chat-time'));
      row.appendChild(stamp);
    }
    const time = stamp.querySelector('.chat-time');
    time.textContent = tsSeconds ? clockTime(tsSeconds) : '';
    if (tsSeconds) time.dateTime = new Date(tsSeconds * 1000).toISOString();
    // A mouse has no swipe: hovering a row shows its time. Not on touch, where VoiceOver would
    // read the title as well as the stamp.
    if (tsSeconds && window.matchMedia && window.matchMedia('(hover: hover)').matches) {
      row.title = new Date(tsSeconds * 1000).toLocaleString(undefined,
        { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    }
    return stamp;
  }

  // Owner bubble. `state` is '' (delivered), 'pending' or 'failed'; the delivery mark is chat_ack_marks.js's.
  // [media hook] With attachments the row is built by chat_media_render.js (same .chat-meta contract).
  function buildOwnerRow(text, tsSeconds, attachments, clientMsgId) {
    if (attachments && attachments.length && window.MineruChatMediaRender) {
      return window.MineruChatMediaRender.buildOwnerMediaRow(text, tsSeconds, attachments, clientMsgId);
    }
    // inline-meta: the delivery mark sits left of the bubble's last line, costing no height.
    const row = el('div', 'chat-row owner inline-meta');
    const bubble = el('div', 'chat-bubble owner-bubble');
    bubble.textContent = text;
    bubble.mineruCopySource = text;   // long-press Copy: exactly what was sent
    row.appendChild(bubble);
    row.appendChild(buildMeta());
    attachStamp(row, tsSeconds);
    return row;
  }

  function setOwnerRowState(row, state, onRetry) {
    row.classList.toggle('pending', state === 'pending');
    row.classList.toggle('failed', state === 'failed');
    const meta = row.querySelector('.chat-meta');
    const old = meta.querySelector('.chat-send-state');
    if (old) old.remove();
    // 'pending' shows chat_ack_marks.js's spinner (no text); 'failed' the Retry button.
    if (state === 'failed') {
      const retry = el('button', 'chat-send-state chat-retry', 'Not sent · Retry');
      retry.type = 'button';
      retry.addEventListener('click', onRetry);
      meta.appendChild(retry);
    }
  }

  function wrapTables(root) {
    root.querySelectorAll('table').forEach(function (table) {
      const wrap = el('div', 'chat-table-wrap');
      table.parentNode.insertBefore(wrap, table);
      wrap.appendChild(table);
    });
  }

  // Paths and images (chat_links.js). Brief paths need the feed dirs, so bubbles drawn before
  // /api/feeds answered are linked again once it does (the rewrite is idempotent).
  function decorateWorkspaceContent(bubble, markdown) {
    const links = window.MineruChatLinks;
    if (!links) return;
    links.decorateBubble(bubble, markdown);
    links.loadFeedDirs(relinkAllBubbles);
  }

  // Markdown bubbles only: plain-text bubbles (imported rows, the parse fallback) are never linked.
  function relinkAllBubbles() {
    document.querySelectorAll('.assistant-bubble.chat-markdown').forEach(window.MineruChatLinks.linkifyPaths);
  }

  // One assistant bubble of sanitized Markdown, without its row (also a delivered photo's caption).
  function buildMarkdownBubble(markdown) {
    const bubble = el('div', 'chat-bubble assistant-bubble chat-markdown');
    bubble.innerHTML = renderMarkdownSafe(markdown || '');
    decorateReaderLinks(bubble);
    decorateWorkspaceContent(bubble, markdown || '');
    wrapTables(bubble);
    return bubble;
  }

  // `copySource`: what Copy gives when it is not the Markdown itself (chat_delivery_rows.js).
  function buildAssistantRow(markdown, tsSeconds, copySource) {
    const source = typeof copySource === 'string' ? copySource : markdown || '';
    return assistantRowAround(buildMarkdownBubble(markdown), source, tsSeconds);
  }

  // [origin hook] An assistant bubble as plain text (no markdown, no links): imported rows, and the
  // fallback when markdown cannot parse a body.
  function buildPlainAssistantRow(text, tsSeconds) {
    const bubble = el('div', 'chat-bubble assistant-bubble chat-plain');
    bubble.textContent = text || '';
    return assistantRowAround(bubble, text || '', tsSeconds);
  }

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const COPY_GLYPHS = {
    copy: ['M5.5 5.5h7v8h-7z', 'M3.5 10.5v-8h7'],   // two stacked rectangles
    done: ['M3.5 8.5l3 3 6-7'],
    failed: ['M4.5 4.5l7 7', 'M11.5 4.5l-7 7'],
  };
  const COPY_LABELS = { copy: 'Copy', done: 'Copied', failed: 'Copy failed' };
  const COPY_CONFIRM_MS = 1500;

  function setCopyGlyph(button, state) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('aria-hidden', 'true');
    COPY_GLYPHS[state].forEach(function (d) {
      const path = document.createElementNS(SVG_NS, 'path');
      path.setAttribute('d', d);
      svg.appendChild(path);
    });
    button.replaceChildren(svg);
    button.dataset.state = state;
    button.setAttribute('aria-label', COPY_LABELS[state]);
  }

  // A faint icon button; the 44 pt hit area is touch.css's ::after, not the 16 pt glyph.
  function buildCopyButton(source) {
    const copy = el('button', 'chat-copy');
    copy.type = 'button';
    setCopyGlyph(copy, 'copy');
    let resetTimer = 0;
    copy.addEventListener('click', function () {
      function show(state) {
        setCopyGlyph(copy, state);
        window.clearTimeout(resetTimer);
        resetTimer = window.setTimeout(function () { setCopyGlyph(copy, 'copy'); }, COPY_CONFIRM_MS);
      }
      copyText(source).then(function () { show('done'); }, function () { show('failed'); });
    });
    return copy;
  }

  function assistantRowAround(bubble, source, tsSeconds) {
    // inline-meta: the copy icon sits beside the bubble's last line instead of on a line of its own.
    const row = el('div', 'chat-row assistant inline-meta');
    bubble.mineruCopySource = source;   // the long-press Copy copies the source, like the copy icon
    row.appendChild(bubble);
    const meta = buildMeta();
    meta.appendChild(buildCopyButton(source));
    row.appendChild(meta);
    attachStamp(row, tsSeconds);
    return row;
  }

  function buildNoticeRow(text, level) {
    const row = el('div', 'chat-notice' + (level === 'warning' ? ' warning' : ''));
    row.appendChild(el('span', 'chat-notice-text', text || ''));
    return row;
  }

  const Steps = () => window.MineruChatStepLines;

  // One always-open block per turn: a thin muted line per step (chat_step_lines.js).
  function buildStatusGroup() {
    const group = el('div', 'chat-status');
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', 'Steps');
    group.appendChild(el('ol', 'chat-status-list'));
    group._lines = [];
    return group;
  }

  // Status lines come from the log: only real strings/numbers are used (an object with a
  // broken toString would otherwise throw and hide every later event in the batch).
  function textField(value) { return typeof value === 'string' ? value : ''; }

  function isToolLine(line) {
    return textField(line.kind).toLowerCase() === 'tool';
  }

  function toolLinesOnly(lines) {
    return (Array.isArray(lines) ? lines : []).filter(function (line) {
      return line && typeof line === 'object' && isToolLine(line);
    });
  }

  // Redraws the whole (short) list: merging can fold a new line into the previous one.
  function appendStatusLines(group, lines) {
    (lines || []).forEach(function (line) {
      if (line && typeof line === 'object' && isToolLine(line)) group._lines.push(line);
    });
    const list = group.querySelector('.chat-status-list');
    const steps = Steps().mergeStepLines(group._lines.map(Steps().describeStepLine));
    list.replaceChildren.apply(list, steps.map(Steps().buildStepItem));
  }

  // While its turn runs, the block's last line pulses (CSS on .live), like a messenger's live status.
  function setStatusLive(group, live) {
    if (group._live === live) return;
    group._live = live;
    group.classList.toggle('live', live);
  }

  window.MineruChatRender = {
    el, dayKey, buildDaySeparator, buildOwnerRow, setOwnerRowState, buildMeta,
    buildMarkdownBubble, buildAssistantRow, buildPlainAssistantRow, attachStamp, buildCopyButton, buildNoticeRow, buildStatusGroup, appendStatusLines, setStatusLive, toolLinesOnly,
    copyText,
  };
})();
