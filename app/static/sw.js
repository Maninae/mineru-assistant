/*
 * Service worker: app shell cache + Web Push receiver.
 *
 *   1. Cache the shell (index HTML + the static assets below) so the UI comes up
 *      offline with the DOMPurify sanitizer available.
 *   2. Receive Web Push notifications (scripts/push_send.py), show them, and on
 *      tap route an open window (or a new one) to the deep-link hash.
 *
 * Cache rules (security contract, phase-2 CONTRACTS.md section 14):
 * - Navigation HTML is cached ONLY when the response says `X-App-Page: shell`
 *   (the lock screen says `lock`), and only for `/`. Navigations are
 *   network-first; the cached shell is an offline fallback only.
 * - Otherwise only the exact same-origin paths in STATIC_ASSETS are cached
 *   (no query strings). Never /api/*, /raw/*, /sandbox/*, /secret*, /lock.
 * - Everything is network-first: a cache entry is served only when the network
 *   fails, so an entry written by any other same-origin script is overwritten
 *   on the next online load instead of being served.
 * - install starts from an EMPTY cache (a same-origin script could have
 *   pre-created the next cache name) and activate deletes every other cache,
 *   so a poisoned older cache cannot survive an upgrade.
 *
 * Bump SHELL_CACHE whenever STATIC_ASSETS or these rules change.
 * v13: web chat. v14: chat_messages.css + chat_presence.js.
 * v15: shell-only navigation caching, static allowlist, wipe-all on upgrade.
 */

const SHELL_CACHE = 'mineru-shell-v15';
const SHELL_PATH = '/';
const PAGE_HEADER = 'X-App-Page';
const STATIC_ASSETS = [
  '/static/css/tokens.css',
  '/static/css/layout.css',
  '/static/css/components.css',
  '/static/css/chat.css',
  '/static/css/chat_messages.css',
  '/static/js/api.js',
  '/static/js/router.js',
  '/static/js/theme.js',
  '/static/js/search.js',
  '/static/js/answer_composer.js',
  '/static/js/inbox.js',
  '/static/js/library.js',
  '/static/js/pulse.js',
  '/static/js/push.js',
  '/static/js/chat_render.js',
  '/static/js/chat_stream.js',
  '/static/js/chat_outbox.js',
  '/static/js/chat_composer.js',
  '/static/js/chat_viewport.js',
  '/static/js/chat_banner.js',
  '/static/js/chat_presence.js',
  '/static/js/chat.js',
  '/static/js/app.js',
  '/static/vendor/marked.min.js',
  '/static/vendor/purify.min.js',
  '/static/icons/favicon.svg',
  '/manifest.webmanifest',
];

const STATIC_ASSET_SET = new Set(STATIC_ASSETS);

function isCacheableResponse(response) {
  return !!response && response.ok && response.type === 'basic' && !response.redirected;
}

function isShellResponse(response) {
  return isCacheableResponse(response) && response.headers.get(PAGE_HEADER) === 'shell';
}

async function cacheShellIfGenuine(response) {
  if (!isShellResponse(response)) return;
  const cache = await caches.open(SHELL_CACHE);
  await cache.put(SHELL_PATH, response.clone());
}

// ---- Lifecycle ---------------------------------------------------------------

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    await caches.delete(SHELL_CACHE);
    const cache = await caches.open(SHELL_CACHE);
    await cache.addAll(STATIC_ASSETS);
    const shell = await fetch(SHELL_PATH, { cache: 'no-store' });
    await cacheShellIfGenuine(shell);
  })().catch(() => {}));
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== SHELL_CACHE).map((k) => caches.delete(k))))
  );
  self.clients.claim();
});

// ---- Fetch -------------------------------------------------------------------

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (request.mode === 'navigate') {
    // Only the app shell at `/` is ever served from cache, and only when offline.
    if (url.pathname !== SHELL_PATH) return;
    event.respondWith((async () => {
      try {
        const response = await fetch(request);
        await cacheShellIfGenuine(response);
        return response;
      } catch (offline) {
        const cached = await caches.match(SHELL_PATH, { cacheName: SHELL_CACHE });
        if (cached) return cached;
        throw offline;
      }
    })());
    return;
  }

  // Static assets: exact allowlisted path, no query; network-first, so a cache entry is
  // only ever served offline and every online load overwrites it. Everything else: network.
  if (url.search || !STATIC_ASSET_SET.has(url.pathname)) return;
  event.respondWith((async () => {
    const cache = await caches.open(SHELL_CACHE);
    try {
      const response = await fetch(request);
      if (isCacheableResponse(response)) await cache.put(url.pathname, response.clone());
      return response;
    } catch (offline) {
      const cached = await cache.match(url.pathname);
      if (cached) return cached;
      throw offline;
    }
  })());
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
