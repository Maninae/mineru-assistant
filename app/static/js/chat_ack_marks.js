/*
 * The small delivery mark beside an owner message's time (contract #19, delivery state).
 *
 *   sending    spinner           tap Send, until the POST answers
 *   sent       one check         POST 200: logged and spooled on the home server
 *   received   two checks        `ack received`: the Mac's session picked it up
 *   done       fades out         `ack done`: the turn that used it finished
 *   cleared    no mark           `ack cleared`: the session bailed (locked, ...)
 *   failed     no mark           the row shows "Not sent · Retry" (chat_render.js)
 *
 * Keyed by client_msg_id. Acks are ephemeral events that also replay from the
 * on-device cache, so a reloaded page shows the right mark. A state never moves
 * backwards (a late POST 200 after `received` keeps two checks), with one exception:
 * `cleared` takes back sent / received (the session dropped the message; the daemon
 * sends it on a restart-cut turn, a lock, a failure), and a later `received` moves it
 * on again. Stateless DOM helpers; chat_owner_rows.js and chat.js call in.
 */
(function () {
  'use strict';

  // cleared sits below received, so a message the session bailed on can be picked up again after an unlock.
  const ORDER = { failed: 0, sending: 1, sent: 2, cleared: 2.5, received: 3, done: 4 };
  const LABELS = { sending: 'Sending', sent: 'Sent', received: 'Received by Mineru' };
  const FADE_MS = 700;
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const CLIENT_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

  const rows = new Map();     // id -> row element
  const states = new Map();   // id -> state

  function svgPath(d) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('viewBox', '0 0 20 12');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', d);
    svg.appendChild(path);
    return svg;
  }

  function buildMark(state) {
    const mark = document.createElement('span');
    mark.className = 'chat-ack chat-ack-' + state;
    mark.setAttribute('role', 'img');
    mark.setAttribute('aria-label', LABELS[state] || '');
    if (state === 'sending') {
      mark.appendChild(document.createElement('span')).className = 'chat-ack-spinner';
    } else if (state === 'sent') {
      mark.appendChild(svgPath('M3 6.5 6 9.5 12 2.5'));
    } else {
      mark.appendChild(svgPath('M1 6.5 4 9.5 10 2.5M8 9.5 15 2.5'));
    }
    return mark;
  }

  function paint(id, options) {
    const row = rows.get(id);
    if (!row) return;
    const meta = row.querySelector('.chat-meta');
    if (!meta) return;
    const old = meta.querySelector('.chat-ack');
    const state = states.get(id);
    if (state === 'done' && old && !(options && options.instant)) {
      old.classList.add('chat-ack-fading');
      window.setTimeout(function () { if (old.parentNode) old.remove(); }, FADE_MS);
      return;
    }
    if (old) old.remove();
    if (state === 'sending' || state === 'sent' || state === 'received') meta.appendChild(buildMark(state));
  }

  // Move `id` forward to `state` (never back, except an explicit resend or a failure).
  function advance(id, state, options) {
    if (!CLIENT_ID_PATTERN.test(String(id))) return;
    const current = states.get(id);
    const force = options && options.force;
    if (!force && current && ORDER[state] < ORDER[current]) return;
    if (current === state && !force) return;
    states.set(id, state);
    paint(id, options);
  }

  // A row for `id` exists now (optimistic, or the history echo replaced it): show what is known.
  function attach(id, row) {
    if (!CLIENT_ID_PATTERN.test(String(id)) || !row) return;
    rows.set(id, row);
    paint(id, { instant: true });
  }

  function sending(id, row) { if (row) rows.set(id, row); advance(id, 'sending', { force: true }); }
  function confirmed(id) { advance(id, 'sent'); }
  function failed(id) { advance(id, 'failed', { force: true }); }

  // An `ack` event: {client_msg_ids: [...], state: received|done|cleared}. `instant` while replaying history.
  function applyAck(meta, options) {
    if (!meta || !Array.isArray(meta.client_msg_ids)) return;
    const state = meta.state;
    if (state !== 'received' && state !== 'done' && state !== 'cleared') return;
    meta.client_msg_ids.forEach(function (id) {
      if (typeof id !== 'string') return;
      // cleared overrides any earlier mark except done (a finished turn already used the message).
      const takesBack = state === 'cleared' && states.get(id) !== 'done';
      advance(id, state, takesBack ? Object.assign({}, options, { force: true }) : options);
    });
  }

  function stateOf(id) { return states.get(id) || null; }

  function reset() { rows.clear(); states.clear(); }

  window.MineruChatAckMarks = { attach, sending, confirmed, failed, applyAck, stateOf, reset };
})();
