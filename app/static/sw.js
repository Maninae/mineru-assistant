/*
 * Service worker: hash-checked app-shell cache + Web Push receiver (contract #21).
 *
 *   1. Serve the app shell (index.html, JS, CSS, vendor, icons, manifest) from Cache
 *      Storage so a launch paints without the network.
 *   2. Receive Web Push notifications (scripts/push_send.py) and route taps.
 *
 * Trust root: SHELL_BUILD below is compiled in by the server (`shell_manifest.py`
 * replaces the placeholder with `{build_id, files: {path: sha256}}`). This file is
 * served `no-cache` and never stored in Cache Storage, so it is always the server's
 * current word on which bytes are valid code. Rules:
 * - Cached bytes are served only if their SHA-256 matches SHELL_BUILD.files; a
 *   mismatch drops the entry and goes to the network. A same-origin script can write
 *   any cache, so the hash (not the cache) is what makes cached code trustworthy.
 * - Install fetches every file with `cache: 'reload'`, checks each hash, and fails the
 *   whole install on any mismatch (the old worker stays in charge). The cache starts
 *   empty (`mineru-shell-<build_id>` could have been pre-created).
 * - Activate deletes every other cache, claims clients and posts `mineru-sw-updated`.
 * - Fetch is an allowlist: GET, same origin, no query, a path in SHELL_BUILD.files,
 *   or a navigation to `/`. Everything else (every /api/*, /raw/*, /sandbox/*, /lock,
 *   /secret, chat media) returns before respondWith: plain network, never cached.
 * - `/` is stored only from a response that says `X-App-Page: shell` (never the lock screen).
 * - Cached responses keep the server's security headers (the shell's CSP lives there).
 * - No background revalidation: the hash pins the content, and a new build arrives as a new sw.js.
 *
 * Kill switch (recovers every device on its next launch): serve a sw.js whose install
 * calls skipWaiting and whose activate deletes every cache and calls registration.unregister().
 */

// Replaced at serve time by shell_manifest.py; null (pass-through, no cache) when served raw.
const SHELL_BUILD = /*__SHELL_MANIFEST__*/null;

const CACHE_PREFIX = 'mineru-shell-';
const SHELL_FILES = (SHELL_BUILD && SHELL_BUILD.files) || {};
const BUILD_ID = (SHELL_BUILD && SHELL_BUILD.build_id) || '';
const SHELL_CACHE = CACHE_PREFIX + (BUILD_ID || 'none');
const SHELL_PATH = '/';
const APP_PAGE_SHELL = 'shell';
// Never answered from a cache, whatever the manifest says (checked before the allowlist).
const NETWORK_ONLY_PREFIXES = ['/api/', '/raw/', '/sandbox/', '/lock', '/secret'];
// Server headers a cached copy keeps (CSP included); encoding/length are dropped (the body is decoded).
const KEPT_HEADERS = [
  'content-type', 'content-security-policy', 'x-content-type-options', 'referrer-policy',
  'x-frame-options', 'x-app-page', 'x-app-build', 'x-app-gate', 'cross-origin-opener-policy',
];

const OFFLINE_HTML = '<!doctype html><html lang="en"><head><meta charset="utf-8">'
  + '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
  + '<title>Offline</title><style>body{margin:0;min-height:100vh;display:flex;align-items:center;'
  + 'justify-content:center;font:16px -apple-system,BlinkMacSystemFont,sans-serif;color:#57575c;'
  + 'background:#fff;text-align:center;padding:24px}</style></head>'
  + '<body><p>You are offline.<br>Reconnect, then reopen the app.</p></body></html>';
const OFFLINE_HEADERS = {
  'Content-Type': 'text/html; charset=utf-8',
  'Cache-Control': 'no-store',
  'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
};

function hasShell() { return !!BUILD_ID; }

function isNetworkOnlyPath(path) {
  return NETWORK_ONLY_PREFIXES.some(function (prefix) { return path === prefix || path.startsWith(prefix); });
}

async function sha256Hex(buffer) {
  const digest = await crypto.subtle.digest('SHA-256', buffer);
  return Array.from(new Uint8Array(digest)).map(function (b) { return b.toString(16).padStart(2, '0'); }).join('');
}

function keptHeaders(response) {
  const headers = new Headers();
  KEPT_HEADERS.forEach(function (name) {
    const value = response.headers.get(name);
    if (value !== null) headers.set(name, value);
  });
  return headers;
}

// A network response worth storing for `path`, as a fresh Response over its checked bytes; else null.
async function verifiedCopy(path, response) {
  if (!response || !response.ok || response.type !== 'basic' || response.redirected) return null;
  if (path === SHELL_PATH && response.headers.get('X-App-Page') !== APP_PAGE_SHELL) return null;
  const body = await response.clone().arrayBuffer();
  if (await sha256Hex(body) !== SHELL_FILES[path]) return null;
  return new Response(body, { status: 200, headers: keptHeaders(response) });
}

// ---- Lifecycle ---------------------------------------------------------------

self.addEventListener('install', (event) => {
  self.skipWaiting();
  if (!hasShell()) return;
  event.waitUntil((async () => {
    await caches.delete(SHELL_CACHE);
    const cache = await caches.open(SHELL_CACHE);
    await Promise.all(Object.keys(SHELL_FILES).map(async (path) => {
      const response = await fetch(path, { cache: 'reload', credentials: 'same-origin' });
      const copy = await verifiedCopy(path, response);
      if (!copy) throw new Error('shell file failed its check: ' + path);
      await cache.put(path, copy);
    }));
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter((key) => key !== SHELL_CACHE || !hasShell()).map((key) => caches.delete(key)));
    await self.clients.claim();
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    windows.forEach((client) => {
      try { client.postMessage({ type: 'mineru-sw-updated', build_id: BUILD_ID }); } catch (_ignore) { /* closed */ }
    });
  })());
});

// The page asks which build is serving it (sw_update.js), over a MessageChannel.
self.addEventListener('message', (event) => {
  const data = event.data || {};
  if (data.type !== 'mineru-sw-build' || !event.ports || !event.ports[0]) return;
  event.ports[0].postMessage({ type: 'mineru-sw-build', build_id: BUILD_ID });
});

// ---- Fetch -------------------------------------------------------------------

async function shellResponse(path, request, isNavigation) {
  const cache = await caches.open(SHELL_CACHE);
  const cached = await cache.match(path);
  if (cached) {
    const body = await cached.clone().arrayBuffer();
    if (await sha256Hex(body) === SHELL_FILES[path]) return cached;
    await cache.delete(path);   // planted or corrupt: never served
  }
  try {
    const response = await fetch(isNavigation ? path : request, { credentials: 'same-origin' });
    const copy = await verifiedCopy(path, response);
    if (copy) await cache.put(path, copy.clone());
    return response;
  } catch (offline) {
    if (isNavigation) return new Response(OFFLINE_HTML, { status: 503, headers: OFFLINE_HEADERS });
    throw offline;
  }
}

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (url.search) return;
  const path = url.pathname;
  if (isNetworkOnlyPath(path)) return;
  if (request.mode === 'navigate') {
    if (path !== SHELL_PATH) return;
    if (!hasShell()) {
      event.respondWith(fetch(request).catch(() => new Response(OFFLINE_HTML, { status: 503, headers: OFFLINE_HEADERS })));
      return;
    }
    event.respondWith(shellResponse(SHELL_PATH, request, true));
    return;
  }
  if (!hasShell() || path === SHELL_PATH || !Object.prototype.hasOwnProperty.call(SHELL_FILES, path)) return;
  event.respondWith(shellResponse(path, request, false));
});

// ---- Web Push: showNotification + notificationclick -------------------------

// Payload shapes (from scripts/push_send.py):
//   legacy:      {title, body, url?, tag?}
//   declarative: {web_push: 8030, notification: {title, body, navigate, tag}}
// When `notification` is present its fields win, falling back to the legacy
// top-level fields. Every field is coerced to a string before it reaches the
// OS surface: a malformed payload still shows SOMETHING rather than dropping.
const FALLBACK_TITLE = 'Mineru';
const FALLBACK_BODY = 'New brief.';
const NOTIFICATION_ICON = '/static/icons/apple-touch-icon-180.png';
const NOTIFICATION_BADGE = '/static/icons/favicon.svg';

function parsePushPayload(event) {
  if (!event.data) return {};
  try {
    return event.data.json() || {};
  } catch (_) {
    // Non-JSON payloads shouldn't happen from our sender but keep the SW
    // from swallowing an event silently — show as body text.
    try { return { body: event.data.text() }; } catch (__) { return {}; }
  }
}

function coerceStringField(value, fallback) {
  if (typeof value !== 'string' || !value) return fallback;
  return value;
}

// The deep link is an in-app hash ('#chat', '#brief/...'), or a same-origin
// URL whose hash we keep; anything else collapses to the app landing.
function deepLinkHashFrom(value) {
  if (typeof value !== 'string' || !value) return '';
  if (value.startsWith('#')) return value;
  try {
    const parsed = new URL(value, self.location.origin);
    return parsed.origin === self.location.origin ? parsed.hash : '';
  } catch (_) {
    return '';
  }
}

function normalizePushPayload(payload) {
  const declared = payload && typeof payload.notification === 'object' && payload.notification
    ? payload.notification : {};
  return {
    title: coerceStringField(declared.title, coerceStringField(payload.title, FALLBACK_TITLE)),
    body: coerceStringField(declared.body, coerceStringField(payload.body, FALLBACK_BODY)),
    url: deepLinkHashFrom(declared.navigate) || deepLinkHashFrom(payload.url),
    tag: coerceStringField(declared.tag, coerceStringField(payload.tag, undefined)),
  };
}

self.addEventListener('push', (event) => {
  const notice = normalizePushPayload(parsePushPayload(event));
  event.waitUntil(self.registration.showNotification(notice.title, {
    body: notice.body,
    icon: NOTIFICATION_ICON,
    badge: NOTIFICATION_BADGE,
    tag: notice.tag,
    // Store the deep-link so `notificationclick` can find it without re-parsing.
    data: { url: notice.url },
  }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();

  // Prefer focusing an already-open window over spawning a new one.
  // Deep-link hash (e.g. '#brief/morning/2026-08-20.md') is applied via
  // `focus + navigate`; a plain '/' opens the app landing.
  const deepLinkHash = (event.notification.data && event.notification.data.url) || '';
  const targetPath = '/' + (deepLinkHash.startsWith('#') ? deepLinkHash : '');

  event.waitUntil((async () => {
    const allClients = await self.clients.matchAll({
      type: 'window',
      includeUncontrolled: true,
    });
    for (const client of allClients) {
      // Same origin (we already filter by matchAll returning our client set).
      // If ANY window is open, focus it and route to the deep link.
      try {
        await client.focus();
      } catch (_ignore) { /* focus can throw on backgrounded tabs; keep going */ }
      // Route inside the running app (app.js listens), so a '#chat' tap lands
      // on the chat view without a reload. `navigate` is the fallback.
      if (deepLinkHash) {
        try { client.postMessage({ type: 'mineru-open-hash', hash: deepLinkHash }); return; } catch (_ignore) { /* fall through */ }
        if ('navigate' in client) {
          try { await client.navigate(targetPath); return; } catch (_ignore) { /* fall through */ }
        }
      }
      return;
    }
    // No open window → open a fresh one at the deep link.
    await self.clients.openWindow(targetPath);
  })());
});
