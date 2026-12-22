/*
 * Service worker: Web Push receiver + a minimal, non-executable cache.
 *
 *   1. Receive Web Push notifications (scripts/push_send.py), show them, and on
 *      tap route an open window (or a new one) to the deep-link hash.
 *   2. Keep the app usable-or-honest offline WITHOUT ever serving code from a cache.
 *
 * Cache rules (security, phase-2 CONTRACTS.md sections 13-14 and audit rounds 1-2):
 * - Scripts, styles and HTML are NEVER served from a cache: a same-origin script
 *   can write any cache, so cached code is code an attacker could have planted.
 *   They are not intercepted at all (plain network).
 * - An offline navigation to `/` gets OFFLINE_HTML, built here: no script,
 *   its own strict CSP. Nothing else is synthesized.
 * - Only the inert files in INERT_ASSETS (icons, manifest) are cached, exact
 *   path, no query, network-first (cache used only when the network fails).
 * - install starts from an EMPTY cache (the next cache name could have been
 *   pre-created) and activate deletes every other cache, so an older or planted
 *   cache cannot survive an upgrade.
 *
 * Bump SHELL_CACHE whenever INERT_ASSETS or these rules change.
 * v15: shell-only navigation caching, static allowlist, wipe-all on upgrade.
 * v16: no cached scripts/styles/HTML at all; static offline page.
 */

const SHELL_CACHE = 'mineru-shell-v16';
const SHELL_PATH = '/';
const INERT_ASSETS = [
  '/static/icons/favicon.svg',
  '/static/icons/apple-touch-icon-180.png',
  '/manifest.webmanifest',
];
const INERT_ASSET_SET = new Set(INERT_ASSETS);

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

function isCacheableResponse(response) {
  return !!response && response.ok && response.type === 'basic' && !response.redirected;
}

// ---- Lifecycle ---------------------------------------------------------------

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    await caches.delete(SHELL_CACHE);
    const cache = await caches.open(SHELL_CACHE);
    await cache.addAll(INERT_ASSETS);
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
    if (url.pathname !== SHELL_PATH) return;
    event.respondWith(fetch(request).catch(() => new Response(OFFLINE_HTML, { status: 503, headers: OFFLINE_HEADERS })));
    return;
  }

  // Inert assets only (icons, manifest). Scripts, styles and everything else: plain network.
  if (url.search || !INERT_ASSET_SET.has(url.pathname)) return;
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
