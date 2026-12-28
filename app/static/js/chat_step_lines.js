/*
 * Tool-step lines for the chat's per-turn step block: what each line says and which glyph it gets.
 *
 * Stateless. chat_render.js owns the block's DOM; this module turns one status line from the log
 * ({kind: 'tool', label, code, repeat_count}) into {kind, label, detail, count} and draws it.
 *
 * What the daemon sends (Landline's tool-status formatter, as of Dec 2026): the label may start
 * with an emoji ("📂 Read", "🖼 Reading image", "🌐 Search", "🌐 example.com", "🔀 Subagent: "x"");
 * `code` is the monospace detail (Shell: the command itself, cut to 80 chars; Read/Edit/Write: a
 * path; Search: the query; Skill: its name). Bash's `description` field is NOT passed through, so
 * a Shell line's detail is the command, shown muted and cut to one line.
 *
 * - The emoji is dropped (the glyph replaces it); the word stays ("Shell", "Reading image").
 * - Paths become their file name; a WebFetch line ("🌐 example.com") reads "Web · example.com".
 * - Consecutive lines of the same kind and label merge into one ("Shell ×3"), details joined, so
 *   a 20-command run stays a few lines. Merging is display-only: the group keeps every raw line.
 * - All text goes in through textContent; the glyphs are fixed inline SVG paths.
 */
(function () {
  'use strict';

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const DETAIL_JOIN = ', ';

  // 16x16 stroke glyphs (stroke = currentColor, set in chat_messages.css).
  const GLYPH_PATHS = {
    shell: ['M2.5 3.5h11v9h-11z', 'M5 7l2 1.5L5 10', 'M8.5 10.5H11'],
    search: ['M7 3a4 4 0 1 1 0 8a4 4 0 0 1 0-8z', 'M10 10l3.5 3.5'],
    read: ['M4 2.5h5.5L12 5v8.5H4z', 'M9.5 2.5V5H12', 'M6 8h4', 'M6 10.5h4'],
    image: ['M2.5 3.5h11v9h-11z', 'M2.5 11l3.5-3.5 3 3 1.5-1.5 3 3', 'M10.5 5.5a1 1 0 1 1 0 2a1 1 0 0 1 0-2z'],
    edit: ['M3 13l.6-2.6L10.5 3.5l2 2-6.9 6.9z', 'M9.3 4.7l2 2'],
    web: ['M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 0 1 0-11z', 'M2.5 8h11',
      'M8 2.5c-1.6 1.6-2.4 3.4-2.4 5.5s.8 3.9 2.4 5.5c1.6-1.6 2.4-3.4 2.4-5.5S9.6 4.1 8 2.5z'],
    agent: ['M8 2.8a2.2 2.2 0 1 1 0 4.4a2.2 2.2 0 0 1 0-4.4z', 'M3.8 13.2c.4-2.4 2-3.7 4.2-3.7s3.8 1.3 4.2 3.7'],
    skill: ['M3.5 3h6.5a2 2 0 0 1 2 2v8H5.5a2 2 0 0 1-2-2z', 'M3.5 11a2 2 0 0 1 2-2H12'],
    other: ['M8 6.5a1.5 1.5 0 1 1 0 3a1.5 1.5 0 0 1 0-3z'],
  };

  function textField(value) { return typeof value === 'string' ? value : ''; }
  function countField(value) { return typeof value === 'number' && isFinite(value) && value >= 1 ? Math.floor(value) : 1; }

  // "📂 Read" -> "Read": drop any leading run that is not a letter or digit (emoji, variation selectors).
  function stripLeadingSymbols(text) {
    return text.replace(/^[^\p{L}\p{N}]+/u, '').trim();
  }

  function fileName(path) {
    const trimmed = path.replace(/\/+$/, '');
    const slash = trimmed.lastIndexOf('/');
    return slash === -1 ? trimmed : trimmed.slice(slash + 1);
  }

  function looksLikeDomain(text) { return /^([a-z0-9-]+(\.[a-z0-9-]+)+|localhost)(:\d+)?$/i.test(text); }

  // One raw status line -> {kind, label, detail, count}. Never throws on odd input.
  function describeStepLine(line) {
    const rawLabel = stripLeadingSymbols(textField(line && line.label));
    const code = textField(line && line.code).trim();
    const count = countField(line && line.repeat_count);
    const lower = rawLabel.toLowerCase();
    if (lower === 'shell' || lower === 'bash') return { kind: 'shell', label: 'Shell', detail: code, count: count };
    if (lower === 'reading image') return { kind: 'image', label: 'Reading image', detail: '', count: count };
    if (lower === 'read') return { kind: 'read', label: 'Read', detail: code ? fileName(code) : '', count: count };
    if (lower === 'edit' || lower === 'write') {
      return { kind: 'edit', label: rawLabel, detail: code ? fileName(code) : '', count: count };
    }
    if (lower === 'grep' || lower === 'glob' || lower === 'find') {
      return { kind: 'search', label: 'Search files', detail: code, count: count };
    }
    if (lower === 'search' || lower === 'web search') return { kind: 'web', label: 'Web search', detail: code, count: count };
    if (lower === 'skill') return { kind: 'skill', label: 'Skill', detail: code.replace(/^\//, ''), count: count };
    if (lower.indexOf('subagent') === 0) {
      const quoted = rawLabel.match(/"(.*)"/);
      return { kind: 'agent', label: 'Subagent', detail: quoted ? quoted[1] : code, count: count };
    }
    if (looksLikeDomain(rawLabel)) return { kind: 'web', label: 'Web', detail: rawLabel, count: count };
    return { kind: 'other', label: rawLabel || 'Step', detail: code, count: count };
  }

  // Consecutive same kind + label merge into one display line; details join without repeats.
  function mergeStepLines(descriptions) {
    const merged = [];
    descriptions.forEach(function (step) {
      const last = merged[merged.length - 1];
      if (last && last.kind === step.kind && last.label === step.label) {
        last.count += step.count;
        if (step.detail && last.details.indexOf(step.detail) === -1) last.details.push(step.detail);
        return;
      }
      merged.push({ kind: step.kind, label: step.label, count: step.count, details: step.detail ? [step.detail] : [] });
    });
    return merged.map(function (step) {
      return { kind: step.kind, label: step.label, count: step.count, detail: step.details.join(DETAIL_JOIN) };
    });
  }

  function buildGlyph(kind) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('class', 'chat-step-glyph');
    (GLYPH_PATHS[kind] || GLYPH_PATHS.other).forEach(function (d) {
      const path = document.createElementNS(SVG_NS, 'path');
      path.setAttribute('d', d);
      svg.appendChild(path);
    });
    return svg;
  }

  // <li> for one merged step: glyph, label, "×N", then the detail (cut to one line by CSS).
  function buildStepItem(step) {
    const item = document.createElement('li');
    item.className = 'chat-status-item';
    item.dataset.kind = step.kind;
    item.appendChild(buildGlyph(step.kind));
    const label = document.createElement('span');
    label.className = 'chat-status-label';
    label.textContent = step.label;
    item.appendChild(label);
    if (step.count > 1) {
      const repeat = document.createElement('span');
      repeat.className = 'chat-status-repeat';
      repeat.textContent = '\u00D7' + step.count;
      item.appendChild(repeat);
    }
    if (step.detail) {
      const detail = document.createElement('span');
      detail.className = 'chat-status-detail' + (step.kind === 'shell' ? ' code' : '');
      detail.textContent = step.detail;
      item.appendChild(detail);
    }
    return item;
  }

  window.MineruChatStepLines = { describeStepLine, mergeStepLines, buildStepItem, buildGlyph, GLYPH_PATHS };
})();
