/*
 * The one loader for chat media from /api/chat/media/<id>, and the owner of every blob URL
 * a chat media element shows.
 *
 * Why: the server caps concurrent media streams (12, then 503 + Retry-After), and an
 * <img> cannot tell that 503 from a 404, so a long photo history on a slow link used to
 * turn real photos "Expired". Here:
 * - Photos: fetch() (same origin, credentials included) through ONE queue, at most
 *   MAX_CONCURRENT_FETCHES at a time, and only for elements near the visible part of
 *   #chat-scroll (IntersectionObserver, NEAR_MARGIN; the nearest-to-bottom first). The
 *   response becomes a blob URL for the element. 200/206: show. 404/410: onExpired.
 *   503/429: retry after Retry-After (or the backoff, whichever is longer), forever while
 *   the page is visible. A network error or any other status: retry with backoff.
 * - Video and audio need Range streaming, so they keep a direct src: a video gets its src
 *   (preload="metadata") only once it is near view; audio is preload="none" (nothing is
 *   fetched until play). An element error re-checks with a HEAD fetch: 404 -> expired;
 *   503 / 429 / network -> retry with backoff, forever while visible; 200 means the server
 *   is fine and the element failed for its own reason, so after PLAYBACK_RETRIES_WHEN_SERVER_OK
 *   of those onFailed runs ("Can't play").
 * - Sources only ever come from a media id (validated here) or from a blob URL this page
 *   made itself (registerLocalPreview, called by the tray for its own uploads). Event data
 *   never supplies a URL.
 * - Blob URLs: each element owns at most one (adopt); a URL is revoked once no connected
 *   element shows it and no tray chip holds it (holdLocal / releaseLocal). Send turns a
 *   chip's hold into a hand-off (handOff): the URL stays alive until the first element
 *   adopts it, because a later message's row is built only after the earlier send. A
 *   MutationObserver notices removed elements; a node moved within the same task (pending
 *   row -> log) stays connected and keeps its URL.
 * - window.MineruChatMediaQueue.debugCounts() reports what is live (for the QA drivers).
 */
(function () {
  'use strict';

  const MEDIA_ID_PATTERN = /^[0-9a-f]{24}$/;
  const MAX_CONCURRENT_FETCHES = 4;
  const NEAR_MARGIN = '1200px 0px';
  const BACKOFF_STEPS_MS = [1000, 2000, 4000, 8000, 15000, 30000];
  const BACKOFF_JITTER = 0.25;
  const RETRY_AFTER_MAX_SECONDS = 120;
  const PLAYBACK_RETRIES_WHEN_SERVER_OK = 3;
  const SCROLL_ROOT_ID = 'chat-scroll';

  const ownedUrlByElement = new Map();   // element -> blob URL it shows
  const trayHolds = new Map();           // blob URL -> number of tray chips holding it
  const handedOff = new Set();           // blob URLs a sent chip passed on, until a row element adopts them
  const localPreviewByMediaId = new Map(); // media id -> blob URL this page made for its own upload
  const jobs = [];                       // photo fetches not yet started
  const jobByTarget = new Map();         // observed element -> job
  let activeFetches = 0;
  let nextSequence = 0;
  let wakeTimer = null;
  let observer = null;
  const counters = { created: 0, revoked: 0, fetches: 0, retries: 0 };

  function mediaUrl(mediaId) { return '/api/chat/media/' + mediaId; }

  function backoffMs(attempt, retryAfterSeconds) {
    const step = BACKOFF_STEPS_MS[Math.min(attempt, BACKOFF_STEPS_MS.length - 1)];
    const jittered = step * (1 - BACKOFF_JITTER + Math.random() * 2 * BACKOFF_JITTER);
    const told = retryAfterSeconds > 0 ? Math.min(retryAfterSeconds, RETRY_AFTER_MAX_SECONDS) * 1000 : 0;
    return Math.max(jittered, told);
  }

  function retryAfterSeconds(response) {
    const value = Number.parseInt(response.headers.get('Retry-After') || '', 10);
    return Number.isFinite(value) && value > 0 ? value : 0;
  }

  // ---- blob URL ownership ----------------------------------------------------

  function urlInUse(url) {
    if ((trayHolds.get(url) || 0) > 0 || handedOff.has(url)) return true;
    for (const [element, owned] of ownedUrlByElement) {
      if (owned === url && element.isConnected) return true;
    }
    return false;
  }

  function revokeIfUnused(url) {
    if (!url || urlInUse(url)) return;
    URL.revokeObjectURL(url);
    counters.revoked += 1;
    for (const [mediaId, local] of localPreviewByMediaId) {
      if (local === url) localPreviewByMediaId.delete(mediaId);
    }
  }

  function adopt(element, url) {
    const previous = ownedUrlByElement.get(element);
    ownedUrlByElement.set(element, url);
    handedOff.delete(url);
    if (previous && previous !== url) revokeIfUnused(previous);
  }

  function sweepDisconnected() {
    const released = [];
    ownedUrlByElement.forEach(function (url, element) {
      if (!element.isConnected) { ownedUrlByElement.delete(element); released.push(url); }
    });
    released.forEach(revokeIfUnused);
    jobByTarget.forEach(function (job, target) {
      if (!target.isConnected) dropJob(job);
    });
  }

  if (window.MutationObserver) {
    new MutationObserver(function (records) {
      if (records.some(function (record) { return record.removedNodes.length > 0; })) sweepDisconnected();
    }).observe(document.documentElement, { childList: true, subtree: true });
  }

  // The tray's own preview of an upload it made; returns nothing, URLs come back via localPreview().
  function registerLocalPreview(mediaId, url) {
    if (MEDIA_ID_PATTERN.test(mediaId) && typeof url === 'string' && url.indexOf('blob:') === 0) {
      localPreviewByMediaId.set(mediaId, url);
    }
  }

  function trackCreated() { counters.created += 1; }
  function holdLocal(url) { if (url) trayHolds.set(url, (trayHolds.get(url) || 0) + 1); }
  // A chip that is being sent: its hold becomes a hand-off to the row that will show the media.
  function handOff(url) {
    if (!url) return;
    handedOff.add(url);
    releaseLocal(url);
  }

  function releaseLocal(url) {
    if (!url) return;
    const left = (trayHolds.get(url) || 0) - 1;
    if (left > 0) trayHolds.set(url, left); else trayHolds.delete(url);
    revokeIfUnused(url);
  }

  // ---- photo queue -------------------------------------------------------------

  function ensureObserver() {
    if (observer || !window.IntersectionObserver) return observer;
    const root = document.getElementById(SCROLL_ROOT_ID);
    observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        const job = jobByTarget.get(entry.target);
        if (job) job.near = entry.isIntersecting;
      });
      pump();
    }, { root: root, rootMargin: NEAR_MARGIN });
    return observer;
  }

  function dropJob(job) {
    const index = jobs.indexOf(job);
    if (index !== -1) jobs.splice(index, 1);
    jobByTarget.delete(job.target);
    if (observer) observer.unobserve(job.target);
  }

  function nextJob(now) {
    let best = null;
    for (const job of jobs.slice()) {
      if (!job.element.isConnected && !job.target.isConnected && job.started) { dropJob(job); continue; }
      if (!job.near || job.notBefore > now) continue;
      if (!best || job.sequence > best.sequence) best = job;   // newest (lowest on screen) first
    }
    return best;
  }

  function scheduleWake(now) {
    if (wakeTimer) { clearTimeout(wakeTimer); wakeTimer = null; }
    const waiting = jobs.filter(function (job) { return job.near && job.notBefore > now; });
    if (!waiting.length) return;
    const soonest = Math.min.apply(null, waiting.map(function (job) { return job.notBefore; }));
    wakeTimer = setTimeout(function () { wakeTimer = null; pump(); }, Math.max(50, soonest - now));
  }

  function pump() {
    if (document.hidden) return;
    const now = Date.now();
    while (activeFetches < MAX_CONCURRENT_FETCHES) {
      const job = nextJob(now);
      if (!job) break;
      const index = jobs.indexOf(job);
      jobs.splice(index, 1);
      runJob(job);
    }
    scheduleWake(now);
  }

  function retryLater(job, retryAfter) {
    job.notBefore = Date.now() + backoffMs(job.attempt, retryAfter);
    job.attempt += 1;
    counters.retries += 1;
    jobs.push(job);
  }

  async function runJob(job) {
    job.started = true;
    activeFetches += 1;
    counters.fetches += 1;
    try {
      let response;
      try {
        response = await fetch(mediaUrl(job.mediaId), { credentials: 'same-origin', cache: 'no-store' });
      } catch (_) {
        retryLater(job, 0);
        return;
      }
      if (response.status === 200 || response.status === 206) {
        const blob = await response.blob();
        if (!job.element.isConnected) { dropJob(job); return; }
        const url = URL.createObjectURL(blob);
        trackCreated();
        dropJob(job);
        adopt(job.element, url);
        job.onReady(url);
        return;
      }
      if (response.status === 404 || response.status === 410) { dropJob(job); job.onExpired(); return; }
      retryLater(job, response.status === 503 || response.status === 429 ? retryAfterSeconds(response) : 0);
    } catch (_) {
      retryLater(job, 0);   // the body stream broke mid-read
    } finally {
      activeFetches -= 1;
      pump();
    }
  }

  /*
   * Show the photo for `mediaId` in `img`, loaded through the queue (or this page's own preview).
   * observeTarget: the element whose position decides "near view" (the tile; an empty <img> has no box).
   * handlers: {onExpired()}. A blob that will not decode also counts as expired.
   */
  function loadPhoto(img, mediaId, observeTarget, handlers) {
    if (!MEDIA_ID_PATTERN.test(mediaId)) { handlers.onExpired(); return; }
    img.addEventListener('error', function () { if (img.getAttribute('src')) handlers.onExpired(); });
    const local = localPreviewByMediaId.get(mediaId);
    if (local) { adopt(img, local); img.src = local; return; }
    const job = { element: img, target: observeTarget || img, mediaId: mediaId, near: !window.IntersectionObserver,
      attempt: 0, notBefore: 0, sequence: nextSequence++, onExpired: handlers.onExpired,
      onReady: function (url) { img.src = url; } };
    jobs.push(job);
    jobByTarget.set(job.target, job);
    const io = ensureObserver();
    if (io) io.observe(job.target);
    pump();
  }

  // ---- video / audio: direct src, loaded on demand, errors re-checked with HEAD --------

  function watchPlaybackErrors(mediaEl, mediaId, suffix, handlers) {
    let attempt = 0;
    let serverOkFailures = 0;
    let checking = false;
    function reload() {
      mediaEl.src = mediaUrl(mediaId) + '?retry=' + attempt + suffix;
      mediaEl.load();
    }
    function retry(retryAfter) {
      const delay = backoffMs(attempt, retryAfter);
      attempt += 1;
      counters.retries += 1;
      setTimeout(function waitVisible() {
        if (!mediaEl.isConnected) return;
        if (document.hidden) { document.addEventListener('visibilitychange', waitVisible, { once: true }); return; }
        reload();
      }, delay);
    }
    mediaEl.addEventListener('error', async function () {
      const src = mediaEl.getAttribute('src') || '';
      if (checking || src.indexOf('/api/chat/media/') !== 0) return;   // a local blob: nothing to re-check
      checking = true;
      try {
        const response = await fetch(mediaUrl(mediaId), { method: 'HEAD', credentials: 'same-origin', cache: 'no-store' });
        if (response.status === 404 || response.status === 410) { handlers.onExpired(); return; }
        if (response.ok) {
          serverOkFailures += 1;
          if (serverOkFailures > PLAYBACK_RETRIES_WHEN_SERVER_OK) { handlers.onFailed(); return; }
          retry(0);
          return;
        }
        retry(response.status === 503 || response.status === 429 ? retryAfterSeconds(response) : 0);
      } catch (_) {
        retry(0);
      } finally {
        checking = false;
      }
    });
  }

  function whenNear(target, callback) {
    if (!window.IntersectionObserver) { callback(); return; }
    const root = document.getElementById(SCROLL_ROOT_ID);
    const io = new IntersectionObserver(function (entries) {
      if (entries.some(function (entry) { return entry.isIntersecting; })) { io.disconnect(); callback(); }
    }, { root: root, rootMargin: NEAR_MARGIN });
    io.observe(target);
  }

  // A video: this page's own preview at once, else the server URL once near view. handlers: {onExpired, onFailed}.
  function loadVideo(video, mediaId, observeTarget, suffix, handlers) {
    if (!MEDIA_ID_PATTERN.test(mediaId)) { handlers.onExpired(); return; }
    const local = localPreviewByMediaId.get(mediaId);
    if (local) { adopt(video, local); video.src = local + suffix; return; }
    video.preload = 'none';
    watchPlaybackErrors(video, mediaId, suffix, handlers);
    whenNear(observeTarget || video, function () {
      video.preload = 'metadata';
      video.src = mediaUrl(mediaId) + suffix;
    });
  }

  // A voice note: preload="none", so nothing is fetched until play. handlers: {onExpired, onFailed}.
  function loadAudio(audio, mediaId, handlers) {
    if (!MEDIA_ID_PATTERN.test(mediaId)) { handlers.onExpired(); return; }
    const local = localPreviewByMediaId.get(mediaId);
    if (local) { adopt(audio, local); audio.src = local; return; }
    audio.preload = 'none';
    watchPlaybackErrors(audio, mediaId, '', handlers);
    audio.src = mediaUrl(mediaId);
  }

  // What the viewer should open for a tile's <img>: its blob if loaded, else the server URL.
  function currentSource(img, mediaId) {
    return ownedUrlByElement.get(img) || (MEDIA_ID_PATTERN.test(mediaId) ? mediaUrl(mediaId) : null);
  }

  function debugCounts() {
    let connected = 0;
    ownedUrlByElement.forEach(function (_, element) { if (element.isConnected) connected += 1; });
    const live = new Set(ownedUrlByElement.values());
    trayHolds.forEach(function (_, url) { live.add(url); });
    handedOff.forEach(function (url) { live.add(url); });
    return Object.assign({ ownedElements: connected, liveUrls: live.size, queued: jobs.length,
      active: activeFetches }, counters);
  }

  document.addEventListener('visibilitychange', function () { if (!document.hidden) pump(); });

  window.MineruChatMediaQueue = {
    loadPhoto, loadVideo, loadAudio, currentSource, registerLocalPreview, holdLocal, releaseLocal, handOff,
    debugCounts, mediaUrl,
  };
})();
