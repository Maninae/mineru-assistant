/*
 * Workspace paths and images inside assistant chat bubbles.
 *
 * Replies name files the way an agent writes them: `reports/x.md`,
 * `briefs_morning/morning-2026-12-25.md`, `~/.mineru/reports/x.md`,
 * `/Users/<me>/.mineru/creations/y.html`. Those that the app already serves
 * become in-app links; everything else stays plain text.
 *
 *   - Linkable roots: the Library sources (reports, creations) and the feed
 *     dirs the server lists in /api/feeds. Nothing else (memory/, outbox/,
 *     ~/scratch/...) is ever linked: the app has no route for it.
 *   - The client only BUILDS links; every open goes through the existing
 *     routes (/api/library, /api/brief, /raw/library), which resolve the path
 *     under its root, reject `..` and symlink escapes, and sit behind the gate.
 *     So a wrong or hostile path costs a friendly 404 in the reader, nothing more.
 *   - Paths with a `..`, `.`, empty or dot-prefixed segment, or an extension the
 *     reader does not show, are never linked.
 *   - Text is rewritten with createElement + textContent only (never from markup strings),
 *     after DOMPurify has already sanitized the bubble. <a> and <pre> are skipped,
 *     so links stay links and fenced code stays code; inline `code` is linked.
 *   - Opening from chat PUSHES the reader entry, so Back returns to the chat
 *     (the inbox's own external opener rewrites the current entry to the feed list).
 *
 * Images: the sanitizer strips relative `src`, and the CSP blocks remote ones,
 * so markdown images arrive broken. fixImages() maps each <img> back to its
 * markdown token (marked.lexer, same order and alt) and then
 *   - a served Library raster image renders inline from /raw/library (tap: Library viewer),
 *   - an http(s) image becomes a plain link that opens outside the app,
 *   - anything else (a ~/scratch path, raw HTML) becomes its path as inline code.
 */
(function () {
  'use strict';

  const LIBRARY_ROOTS = ['reports', 'creations'];
  // Mirrors config.EXTENSION_KIND (what the Library reader can show); briefs are markdown only.
  const LIBRARY_EXTENSIONS = ['md', 'txt', 'json', 'csv', 'log', 'png', 'jpg', 'jpeg', 'gif', 'webp', 'pdf', 'html'];
  const IMAGE_EXTENSIONS = ['png', 'jpg', 'jpeg', 'gif', 'webp'];
  const BRIEF_EXTENSIONS = ['md'];
  const MAX_PATH_CHARS = 300;
  const SKIP_TAGS = { A: true, PRE: true, SCRIPT: true, STYLE: true, TEXTAREA: true };
  // An optional workspace prefix (~/.mineru/ or an absolute /Users|home/<me>/.mineru/), then root/rest.
  // The root must follow a boundary, so `/Users/me/Developer/x/reports/a.md` never matches.
  // Every repeat is bounded (prefix 64, rest MAX_PATH_CHARS), so hostile text scans in linear time.
  const PATH_RE = /(^|[\s(\[{"'`>*])((?:~|\/Users\/[^\/\s]{1,64}|\/home\/[^\/\s]{1,64})\/\.mineru\/)?([a-z][a-z0-9_]{0,63})\/([A-Za-z0-9][A-Za-z0-9._\/@()-]{0,299})/g;
  const TRAILING_PUNCTUATION = '.,;:!?)';
  const WORKSPACE_PREFIX_RE = /^(?:~|\/Users\/[^\/\s]{1,64}|\/home\/[^\/\s]{1,64})\/\.mineru\//;
  // One path segment: no dot first (hidden files), no spaces, %, ?, #, backslash or control
  // characters (the server strips leading whitespace, which would unhide `reports/ .x.png`).
  const SEGMENT_RE = /^[A-Za-z0-9_][A-Za-z0-9._@()-]*$/;

  let feedIdByDir = null;       // { 'briefs_morning': 'morning', ... } once /api/feeds answered
  let feedLoad = null;

  function extensionOf(relpath) {
    const match = /\.([A-Za-z0-9]+)$/.exec(relpath);
    return match ? match[1].toLowerCase() : '';
  }

  function hasOnlyPlainSegments(relpath) {
    return relpath.split('/').every(function (segment) { return SEGMENT_RE.test(segment); });
  }

  function trimTrailingPunctuation(text) {
    let end = text.length;
    while (end > 0 && TRAILING_PUNCTUATION.indexOf(text.charAt(end - 1)) >= 0) end -= 1;
    return text.slice(0, end);
  }

  // root + rest -> { kind: 'library', source, relpath } | { kind: 'brief', feedId, filename } | null.
  function resolveTarget(root, rest) {
    if (!rest || rest.length > MAX_PATH_CHARS || !hasOnlyPlainSegments(rest)) return null;
    const extension = extensionOf(rest);
    if (LIBRARY_ROOTS.indexOf(root) >= 0) {
      return LIBRARY_EXTENSIONS.indexOf(extension) >= 0 ? { kind: 'library', source: root, relpath: rest } : null;
    }
    const feedId = feedIdByDir && Object.prototype.hasOwnProperty.call(feedIdByDir, root) ? feedIdByDir[root] : null;   // map has no prototype
    if (feedId && BRIEF_EXTENSIONS.indexOf(extension) >= 0) return { kind: 'brief', feedId: feedId, filename: rest };
    return null;
  }

  // A whole path string (a markdown image's src) -> target or null.
  function resolvePathString(path) {
    const withoutPrefix = String(path || '').replace(WORKSPACE_PREFIX_RE, '');
    const slash = withoutPrefix.indexOf('/');
    if (slash <= 0) return null;
    const root = withoutPrefix.slice(0, slash);
    if (!/^[a-z][a-z0-9_]*$/.test(root)) return null;
    return resolveTarget(root, withoutPrefix.slice(slash + 1));
  }

  function encodedSegments(relpath) {
    return relpath.split('/').map(encodeURIComponent).join('/');
  }

  function hashFor(target) {
    if (target.kind === 'library') return '#library/' + encodeURIComponent(target.source) + '/' + encodedSegments(target.relpath);
    return '#brief/' + encodeURIComponent(target.feedId) + '/' + encodeURIComponent(target.filename);
  }

  function openTarget(target) {
    if (target.kind === 'library') {
      if (window.MineruLibrary && window.MineruLibrary.openPath) window.MineruLibrary.openPath(target.source, target.relpath);
      return;
    }
    if (!window.MineruInbox || !window.MineruInbox.openBriefFromExternal) return;
    if (window.MineruRouter) window.MineruRouter.navigate({ view: 'brief', feedId: target.feedId, filename: target.filename });
    window.MineruInbox.openBriefFromExternal(target.feedId, target.filename, null, { fromHistory: true });
  }

  function buildLink(target, text) {
    const link = document.createElement('a');
    link.className = 'workspace-path-link';
    link.setAttribute('href', hashFor(target));
    link.textContent = text;
    link.addEventListener('click', function (event) {
      event.preventDefault();
      openTarget(target);
    });
    return link;
  }

  // Pure scan: every linkable path in `source` as { start, text, target }, in order.
  function findPathLinks(source) {
    const found = [];
    PATH_RE.lastIndex = 0;
    let match = PATH_RE.exec(source);
    while (match) {
      const start = match.index + match[1].length;
      const rest = trimTrailingPunctuation(match[4]);
      const target = resolveTarget(match[3], rest);
      if (target) found.push({ start: start, text: (match[2] || '') + match[3] + '/' + rest, target: target });
      match = PATH_RE.exec(source);
    }
    return found;
  }

  function rewriteTextNode(textNode) {
    const source = textNode.nodeValue;
    const links = findPathLinks(source);
    if (!links.length) return;
    const fragment = document.createDocumentFragment();
    let cursor = 0;
    links.forEach(function (link) {
      if (link.start > cursor) fragment.appendChild(document.createTextNode(source.slice(cursor, link.start)));
      fragment.appendChild(buildLink(link.target, link.text));
      cursor = link.start + link.text.length;
    });
    if (cursor < source.length) fragment.appendChild(document.createTextNode(source.slice(cursor)));
    textNode.parentNode.replaceChild(fragment, textNode);
  }

  function insideSkippedTag(node, root) {
    for (let ancestor = node.parentNode; ancestor && ancestor !== root; ancestor = ancestor.parentNode) {
      if (ancestor.nodeType === 1 && SKIP_TAGS[ancestor.tagName]) return true;
    }
    return false;
  }

  // Idempotent: already-linked paths sit inside <a> and are skipped, so a re-run only adds brief links.
  function linkifyPaths(root) {
    if (!root) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const textNodes = [];
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node.nodeValue.indexOf('/') >= 0 && !insideSkippedTag(node, root)) textNodes.push(node);
    }
    textNodes.forEach(rewriteTextNode);
  }

  // Every image source in document order: markdown images as { href, text }, and one { raw: true }
  // per <img> written as raw HTML, so a raw image never borrows a markdown image's source.
  const RAW_IMG_RE = /<ima?ge?\b/gi;   // the HTML parser also turns <image> into <img>
  function imageTokens(markdown) {
    const found = [];
    if (!window.marked || !marked.lexer || !marked.walkTokens) return found;
    try {
      marked.walkTokens(marked.lexer(markdown || '', { gfm: true, breaks: true }), function (token) {
        if (token.type === 'image') found.push({ href: String(token.href || ''), text: String(token.text || '') });
        if (token.type === 'html') {
          const count = (String(token.raw || '').match(RAW_IMG_RE) || []).length;
          for (let i = 0; i < count; i += 1) found.push({ raw: true });
        }
      });
    } catch (_) { /* unparsable: images stay as the sanitizer left them */ }
    return found;
  }

  // Inside an existing link (`[![](x.png)](https://...)`) the image is shown bare: no nested <a>.
  function inlineImage(target, alt, insideLink) {
    const img = document.createElement('img');
    img.setAttribute('src', '/raw/library/' + encodeURIComponent(target.source) + '/' + encodedSegments(target.relpath));
    img.setAttribute('alt', alt);
    img.setAttribute('loading', 'lazy');
    if (insideLink) {
      img.className = 'chat-inline-image-bare';
      img.addEventListener('error', function () { img.replaceWith(plainPath(target.source + '/' + target.relpath)); });
      return img;
    }
    const link = document.createElement('a');
    link.className = 'chat-inline-image';
    link.setAttribute('href', hashFor(target));
    link.addEventListener('click', function (event) { event.preventDefault(); openTarget(target); });
    img.addEventListener('error', function () { link.replaceWith(plainPath(target.source + '/' + target.relpath)); });
    link.appendChild(img);
    return link;
  }

  function plainPath(text) {
    const code = document.createElement('code');
    code.textContent = text;
    return code;
  }

  function externalImageLink(href, alt) {
    const link = document.createElement('a');
    link.setAttribute('href', href);
    link.setAttribute('target', '_blank');
    link.setAttribute('rel', 'noopener noreferrer');
    link.textContent = alt ? alt + ' (image)' : href;
    return link;
  }

  // marked's token.text is the raw alt (`a\_b`, `a *b*`) and the rendered alt is processed (`a_b`,
  // `a b`), so both sides are compared with only their letters and digits.
  function altKey(text) {
    return String(text || '').replace(/[^\p{L}\p{N}]+/gu, '').toLowerCase();
  }

  function fixImages(root, markdown) {
    if (!root) return;
    const images = root.querySelectorAll('img');
    if (!images.length) return;
    const tokens = imageTokens(markdown);
    let cursor = 0;
    // The next source in order when it fits (a raw one, or a markdown one with the same alt);
    // otherwise the first later markdown source with this alt (the sanitizer may drop an image).
    function takeSource(key) {
      const next = tokens[cursor];
      if (next && (next.raw || altKey(next.text) === key)) { cursor += 1; return next; }
      for (let i = cursor; i < tokens.length; i += 1) {
        if (!tokens[i].raw && altKey(tokens[i].text) === key) { cursor = i + 1; return tokens[i]; }
      }
      return null;
    }
    images.forEach(function (img) {
      if (img.closest('.chat-inline-image') || img.classList.contains('chat-inline-image-bare')) return;
      const src = img.getAttribute('src') || '';
      if (/^data:image\//i.test(src)) return;   // CSP allows data: images; keep
      const alt = img.getAttribute('alt') || '';
      const key = altKey(alt);
      const token = takeSource(key);
      const href = token && !token.raw ? token.href : (token ? '' : src);
      const insideLink = !!(img.parentElement && img.parentElement.closest('a'));
      const target = resolvePathString(href);
      if (target && target.kind === 'library' && IMAGE_EXTENSIONS.indexOf(extensionOf(target.relpath)) >= 0) {
        img.replaceWith(inlineImage(target, alt, insideLink));
      } else if (/^https?:\/\//i.test(href) && !insideLink) {
        img.replaceWith(externalImageLink(href, alt));
      } else if (href) {
        img.replaceWith(plainPath(href));
      } else {
        img.replaceWith(document.createTextNode(alt ? '[' + alt + ']' : '[image]'));   // never vanish silently
      }
    });
  }

  // One /api/feeds call per page. `onReady` (deduplicated: pass the same function every time) re-runs
  // linkifyPaths over bubbles drawn before it answered, once, not once per bubble.
  const readyCallbacks = new Set();
  function loadFeedDirs(onReady) {
    if (feedIdByDir) return;
    if (onReady) readyCallbacks.add(onReady);
    if (!feedLoad) {
      feedLoad = window.MineruApi.sharedFeeds().then(function (data) {
        feedIdByDir = feedMapFrom(data);
        const callbacks = Array.from(readyCallbacks);
        readyCallbacks.clear();
        callbacks.forEach(function (callback) { callback(); });
      }).catch(function () { feedLoad = null; });
    }
  }

  function decorateBubble(bubble, markdown) {
    fixImages(bubble, markdown);
    linkifyPaths(bubble);
  }

  function feedMapFrom(data) {
    const map = Object.create(null);
    ((data && data.feeds) || []).forEach(function (feed) {
      if (!feed || typeof feed.id !== 'string') return;
      (feed.dirs || []).forEach(function (dir) {
        if (typeof dir === 'string' && /^[a-z][a-z0-9_]*$/.test(dir) && LIBRARY_ROOTS.indexOf(dir) < 0) map[dir] = feed.id;
      });
    });
    return map;
  }

  // The on-device copy of the feed dirs (chat_cache.js meta `feeds`), so cached bubbles link
  // without a /api/feeds round trip; `replace` adopts a live answer over it.
  function seedFeedDirs(data, replace) {
    if (!feedIdByDir || replace) feedIdByDir = feedMapFrom(data);
  }

  // setFeedDirsForTest: the node harness only (tests/js/chat_links_harness.js).
  function setFeedDirsForTest(map) { feedIdByDir = map; }

  window.MineruChatLinks = {
    decorateBubble, linkifyPaths, loadFeedDirs, resolvePathString, findPathLinks, setFeedDirsForTest,
    seedFeedDirs,
  };
})();
