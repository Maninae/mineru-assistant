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
 *   send_status call), so a turn's status group accumulates lines; while the
 *   turn runs the group shows its latest step (setStatusLive).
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

  function buildMeta(tsSeconds) {
    const meta = el('div', 'chat-meta');
    meta.appendChild(el('time', 'chat-time', tsSeconds ? clockTime(tsSeconds) : ''));
    return meta;
  }

  // Owner bubble. `state` is '' (delivered), 'pending' or 'failed'; the delivery mark is chat_ack_marks.js's.
  // [media hook] With attachments the row is built by chat_media_render.js (same .chat-meta contract).
  function buildOwnerRow(text, tsSeconds, attachments, clientMsgId) {
    if (attachments && attachments.length && window.MineruChatMediaRender) {
      return window.MineruChatMediaRender.buildOwnerMediaRow(text, tsSeconds, attachments, clientMsgId);
    }
    const row = el('div', 'chat-row owner');
    const bubble = el('div', 'chat-bubble owner-bubble');
    bubble.textContent = text;
    bubble.mineruCopySource = text;   // long-press Copy: exactly what was sent
    row.appendChild(bubble);
    row.appendChild(buildMeta(tsSeconds));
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

  function buildAssistantRow(markdown, tsSeconds) {
    const bubble = el('div', 'chat-bubble assistant-bubble chat-markdown');
    bubble.innerHTML = renderMarkdownSafe(markdown || '');
    decorateReaderLinks(bubble);
    decorateWorkspaceContent(bubble, markdown || '');
    wrapTables(bubble);
    return assistantRowAround(bubble, markdown || '', tsSeconds);
  }

  // [origin hook] An assistant bubble as plain text (no markdown, no links): imported rows, and the
  // fallback when markdown cannot parse a body.
  function buildPlainAssistantRow(text, tsSeconds) {
    const bubble = el('div', 'chat-bubble assistant-bubble chat-plain');
    bubble.textContent = text || '';
    return assistantRowAround(bubble, text || '', tsSeconds);
  }

  function assistantRowAround(bubble, source, tsSeconds) {
    const row = el('div', 'chat-row assistant');
    bubble.mineruCopySource = source;   // the long-press Copy copies the source, like the Copy button
    row.appendChild(bubble);
    const meta = buildMeta(tsSeconds);
    const copy = el('button', 'chat-copy', 'Copy');
    copy.type = 'button';
    copy.setAttribute('aria-label', 'Copy message');
    copy.addEventListener('click', function () {
      copyText(source).then(function () {
        copy.textContent = 'Copied';
        window.setTimeout(function () { copy.textContent = 'Copy'; }, 1500);
      }).catch(function () { copy.textContent = 'Copy failed'; });
    });
    meta.appendChild(copy);
    row.appendChild(meta);
    return row;
  }

  function buildNoticeRow(text, level) {
    const row = el('div', 'chat-notice' + (level === 'warning' ? ' warning' : ''));
    row.appendChild(el('span', 'chat-notice-text', text || ''));
    return row;
  }

  // One collapsible muted line per turn: "3 steps: Bash, Read".
  function buildStatusGroup() {
    const details = el('details', 'chat-status');
    const summary = el('summary', 'chat-status-summary');
    details.appendChild(summary);
    details.appendChild(el('ol', 'chat-status-list'));
    details._lines = [];
    return details;
  }

  // Status lines come from the log: only real strings/numbers are used (an object with a
  // broken toString would otherwise throw and hide every later event in the batch).
  function textField(value) { return typeof value === 'string' ? value : ''; }
  function countField(value) { return typeof value === 'number' && isFinite(value) ? value : 1; }

  function isToolLine(line) {
    return textField(line.kind).toLowerCase() === 'tool';
  }

  function toolLinesOnly(lines) {
    return (Array.isArray(lines) ? lines : []).filter(function (line) {
      return line && typeof line === 'object' && isToolLine(line);
    });
  }

  function appendStatusLines(group, lines) {
    const list = group.querySelector('.chat-status-list');
    (lines || []).forEach(function (line) {
      if (!line || typeof line !== 'object') return;
      group._lines.push(line);
      const item = el('li', 'chat-status-item' + (isToolLine(line) ? '' : ' notice'));
      item.appendChild(el('span', 'chat-status-label', textField(line.label)));
      if (textField(line.code)) item.appendChild(el('code', 'chat-status-code', textField(line.code)));
      const repeat = countField(line.repeat_count);
      if (repeat > 1) item.appendChild(el('span', 'chat-status-repeat', '×' + repeat));
      list.appendChild(item);
    });
    refreshStatusSummary(group);
  }

  // While its turn runs the group reads as the current step ("Shell git status"), like a
  // messenger's live status; once the turn ends it settles to "3 steps: Shell, Read".
  function setStatusLive(group, live) {
    if (group._live === live) return;
    group._live = live;
    group.classList.toggle('live', live);
    refreshStatusSummary(group);
  }

  function refreshStatusSummary(group) {
    const summary = group.querySelector('.chat-status-summary');
    const latest = group._live ? latestToolLine(group._lines) : null;
    if (!latest) {
      summary.textContent = summarizeStatus(group._lines);
      return;
    }
    summary.textContent = '';
    summary.appendChild(el('span', 'chat-status-live-label', textField(latest.label).trim() || 'Working'));
    if (textField(latest.code)) summary.appendChild(el('code', 'chat-status-code', textField(latest.code)));
  }

  function latestToolLine(lines) {
    for (let i = lines.length - 1; i >= 0; i -= 1) {
      if (isToolLine(lines[i])) return lines[i];
    }
    return null;
  }

  function summarizeStatus(lines) {
    let steps = 0;
    const labels = [];
    lines.forEach(function (line) {
      if (!isToolLine(line)) return;
      steps += Math.max(1, countField(line.repeat_count));
      const label = textField(line.label).trim();
      if (label && labels.indexOf(label) === -1) labels.push(label);
    });
    const shown = labels.slice(0, 3).join(', ') + (labels.length > 3 ? ', …' : '');
    return steps + (steps === 1 ? ' step' : ' steps') + (shown ? ': ' + shown : '');
  }

  window.MineruChatRender = {
    el, dayKey, buildDaySeparator, buildOwnerRow, setOwnerRowState, buildMeta,
    buildAssistantRow, buildPlainAssistantRow, buildNoticeRow, buildStatusGroup, appendStatusLines, setStatusLive, toolLinesOnly,
    copyText,
  };
})();
