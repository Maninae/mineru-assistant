/*
 * Moving the page onto a new app-shell build (contract #21).
 *
 * The service worker serves the shell from its cache, so a launch after a deploy
 * still shows the OLD build while the new worker installs. When it activates it
 * posts `mineru-sw-updated`; this module then:
 *   - reloads at once if nothing would be lost or yanked (MineruChat.isIdleForReload:
 *     no draft, nothing sending, no attachment chip, no voice note recording, no
 *     keyboard up in the composer, the reader at the newest message),
 *   - otherwise shows a quiet "Update ready · Reload" row and never reloads by
 *     itself: the button does it, or the next launch opens on the new build
 *     (the new worker is already active). A page busy now is never reloaded
 *     later out from under a reply Owen is waiting for.
 * Backstop: every chat API response carries `X-App-Build`. A build different
 * from the page's on two launches in a row asks the worker to update and takes
 * the same path, so a worker that missed an update cannot pin an old shell.
 * A page the worker did not serve (first visit) has no build to compare and
 * never reloads.
 */
(function () {
  'use strict';

  const MISMATCH_KEY = 'mineru-build-mismatch-launches';
  const BUILD_RE = /^[0-9a-f]{16}$/;

  let pageBuild = null;
  let updateReady = false;
  let row = null;
  let serverBuildNoted = false;

  function askControllerBuild() {
    const controller = navigator.serviceWorker && navigator.serviceWorker.controller;
    if (!controller || typeof MessageChannel === 'undefined') return;
    const channel = new MessageChannel();
    channel.port1.onmessage = function (event) {
      const data = event.data || {};
      if (data.type === 'mineru-sw-build' && BUILD_RE.test(String(data.build_id))) pageBuild = data.build_id;
    };
    try { controller.postMessage({ type: 'mineru-sw-build' }, [channel.port2]); } catch (_) { /* no worker */ }
  }

  function idle() {
    const chat = window.MineruChat;
    return !chat || typeof chat.isIdleForReload !== 'function' || chat.isIdleForReload();
  }

  function showRow() {
    if (row) return;
    const composer = document.getElementById('chat-composer');
    if (!composer) return;
    row = document.createElement('div');
    row.className = 'chat-update-ready';
    row.setAttribute('role', 'status');
    const text = document.createElement('span');
    text.textContent = 'Update ready';
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = 'Reload';
    button.addEventListener('click', function () { window.location.reload(); });
    row.appendChild(text);
    row.appendChild(button);
    composer.insertBefore(row, composer.firstChild);
  }

  // Reload now if the page is idle; otherwise offer the row and leave it to Owen (or the next launch).
  function reloadIfIdleElseOffer() {
    if (idle()) { window.location.reload(); return; }
    showRow();
  }

  function onUpdated(buildId) {
    if (!BUILD_RE.test(String(buildId)) || !pageBuild || buildId === pageBuild || updateReady) return;
    updateReady = true;
    reloadIfIdleElseOffer();
  }

  function readMismatchCount() {
    try { return Number(window.localStorage.getItem(MISMATCH_KEY)) || 0; } catch (_) { return 0; }
  }

  function writeMismatchCount(count) {
    try { window.localStorage.setItem(MISMATCH_KEY, String(count)); } catch (_) { /* private mode */ }
  }

  // Once per launch, from the first chat API response's X-App-Build.
  function noteServerBuild(serverBuild) {
    if (serverBuildNoted || !pageBuild || !BUILD_RE.test(String(serverBuild))) return;
    serverBuildNoted = true;
    if (serverBuild === pageBuild) { writeMismatchCount(0); return; }
    const launches = readMismatchCount() + 1;
    writeMismatchCount(launches);
    if (navigator.serviceWorker) {
      navigator.serviceWorker.getRegistration().then(function (registration) {
        if (registration) registration.update().catch(function () { /* offline */ });
      });
    }
    if (launches >= 2 && !updateReady) {
      updateReady = true;
      writeMismatchCount(0);
      reloadIfIdleElseOffer();
    }
  }

  function attach() {
    if (!('serviceWorker' in navigator)) return;
    askControllerBuild();
    navigator.serviceWorker.addEventListener('message', function (event) {
      const data = event.data || {};
      if (data.type === 'mineru-sw-updated') onUpdated(data.build_id);
    });
  }

  attach();
  window.MineruSwUpdate = {
    noteServerBuild,
    pageBuild: function () { return pageBuild; },
  };
})();
