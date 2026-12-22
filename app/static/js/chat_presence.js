/*
 * Chat presence (contract §11): while the chat view is visible, POST
 * {client_id, visible: true} now and every 10 s; on hide or leave, one
 * keepalive POST with visible: false. The server suppresses reply pushes
 * while a visible heartbeat is fresh. Best effort: errors are ignored.
 */
(function () {
  'use strict';

  const PRESENCE_INTERVAL_MS = 10000;

  function create(clientId, shouldBeat) {
    let timer = null;

    function post(visible) {
      fetch('/api/chat/presence', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', keepalive: !visible,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ client_id: clientId, visible: visible }),
      }).catch(function () { /* best effort */ });
    }

    function tick() {
      if (shouldBeat() && document.visibilityState === 'visible') post(true);
    }

    return {
      start: function () {
        window.clearInterval(timer);
        tick();
        timer = window.setInterval(tick, PRESENCE_INTERVAL_MS);
      },
      stop: function () {
        if (timer === null) return;
        window.clearInterval(timer);
        timer = null;
        post(false);
      },
    };
  }

  window.MineruChatPresence = { create };
})();
