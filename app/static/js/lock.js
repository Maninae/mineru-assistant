/*
 * Passphrase lock screen behavior.
 *
 * Tiny, standalone: no app bundle imports, no shared api.js dependency.
 * Submits the passphrase over same-origin fetch to /api/unlock (JSON body,
 * so the server's write-guard for Content-Type=application/json passes)
 * and, on success, reloads the app shell — the freshly-set cookie carries
 * the session forward.
 *
 * A `/secret` store link that lands here keeps its one-time token (the URL fragment) in memory only: it is
 * wiped from the address bar at once and the page returns to the form after unlock.
 *
 * Anywhere else, the app hash the user was on (`/#chat`, or `/lock#chat` from the chat's
 * 401 path) is carried through, so unlock lands back on that view instead of the inbox.
 */
(function () {
  'use strict';

  var form = document.getElementById('lock-form');
  var input = document.getElementById('passphrase');
  var button = document.getElementById('lock-button');
  var message = document.getElementById('lock-message');

  if (!form || !input || !button || !message) return;

  var SECRET_TOKEN_FRAGMENT_PATTERN = /^#[A-Za-z0-9_-]{43}$/;
  // App router hashes only (views, feed ids, file names): anything else falls back to '/'.
  var APP_HASH_PATTERN = /^#[A-Za-z0-9_.~%\/-]{1,300}$/;
  var returnTo = '/';
  var onSecretForm = window.location.pathname === '/secret' || window.location.pathname === '/secret/';
  if (onSecretForm && window.location.hash) {
    // Any fragment is wiped (a mangled link can still hold a live token); only a well-formed one is kept.
    returnTo = SECRET_TOKEN_FRAGMENT_PATTERN.test(window.location.hash) ? '/secret' + window.location.hash : '/secret';
    if (window.history && window.history.replaceState) {
      window.history.replaceState(null, '', window.location.pathname);
    }
  }
  if (!onSecretForm && APP_HASH_PATTERN.test(window.location.hash)) {
    returnTo = '/' + window.location.hash;
  }
  // A newer /secret link opened in this tab while locked replaces the first one (a mangled one forgets it).
  window.addEventListener('hashchange', function () {
    if (!onSecretForm) return;
    returnTo = SECRET_TOKEN_FRAGMENT_PATTERN.test(window.location.hash) ? '/secret' + window.location.hash : '/secret';
    if (window.history && window.history.replaceState) {
      window.history.replaceState(null, '', window.location.pathname);
    }
  });

  function showMessage(text, tone) {
    message.textContent = text || '';
    message.className = 'lock-message';
    if (tone === 'err') message.classList.add('lock-message--err');
    if (tone === 'ok') message.classList.add('lock-message--ok');
  }

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    var passphrase = input.value;
    if (!passphrase) {
      showMessage('Enter a passphrase.', 'err');
      input.focus();
      return;
    }

    button.disabled = true;
    showMessage('');

    fetch('/api/unlock', {
      method: 'POST',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ passphrase: passphrase })
    }).then(function (response) {
      if (response.status === 200) {
        showMessage('Unlocked. Loading…', 'ok');
        // Full navigation so the shell boots cleanly with the new cookie.
        if (returnTo === '/' || (returnTo.charAt(1) === '#' && window.location.pathname !== '/')) {
          // Different path (e.g. /lock -> /#chat): a plain replace is a full navigation.
          window.location.replace(returnTo);
        } else {
          // Same path as this page, so replace() would only change the fragment: restore it, then reload.
          window.history.replaceState(null, '', returnTo);
          window.location.reload();
        }
        return;
      }
      if (response.status === 429) {
        var retryAfter = response.headers.get('Retry-After') || '?';
        showMessage('Too many attempts. Try again in ' + retryAfter + 's.', 'err');
      } else if (response.status === 401) {
        showMessage('Incorrect passphrase.', 'err');
      } else if (response.status === 415) {
        // Should never fire from this page (we send JSON), but handle it.
        showMessage('Bad request.', 'err');
      } else {
        showMessage('Unlock failed.', 'err');
      }
      button.disabled = false;
      // Keep the field focused and selected so a retry is one keystroke.
      input.focus();
      input.select();
    }).catch(function () {
      showMessage('Network error.', 'err');
      button.disabled = false;
      input.focus();
    });
  });
})();
