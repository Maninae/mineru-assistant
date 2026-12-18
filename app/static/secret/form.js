/*
 * The /secret form: read the one-time token from the URL fragment, check it, take the value, store it.
 *
 * - The token lives in the fragment (#...), which the browser never sends to the server, and is wiped
 *   from the address bar and history entry before anything else runs.
 * - The check call never consumes the token (a reload or a link prefetch cannot burn it); only a
 *   successful store does.
 * - The value is read from the field only at Save, sent once, and the fields are cleared on success.
 *   Nothing is written to storage, cookies, or the console.
 */
(function () {
  'use strict';

  var TOKEN_PATTERN = /^[A-Za-z0-9_-]{43}$/;
  var PRINTABLE_ASCII_PATTERN = /^[\x20-\x7e]*$/;
  var DEAD_LINK_TEXT = 'This link has expired or was already used. Send /secret <name> in Telegram for a new one.';
  // A reload lands here too (the token was wiped from the URL on first load); the link itself still works.
  var NO_TOKEN_TEXT = 'Open the link from Telegram again. An unused link keeps working for 10 minutes.';

  var fragment = window.location.hash.replace(/^#/, '');
  if (window.history && window.history.replaceState) {
    window.history.replaceState(null, '', window.location.pathname);
  }
  var oneTimeToken = TOKEN_PATTERN.test(fragment) ? fragment : '';
  fragment = '';

  var eyebrow = document.getElementById('eyebrow');
  var heading = document.getElementById('heading');
  var statusLine = document.getElementById('status');
  var formBlock = document.getElementById('form');
  var replaceWarning = document.getElementById('replace-warning');
  var valueInput = document.getElementById('value');
  var noteInput = document.getElementById('note');
  var toggleButton = document.getElementById('toggle');
  var saveButton = document.getElementById('save');
  var finePrint = document.getElementById('fine-print');

  function postJson(path, payload) {
    return fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      credentials: 'same-origin',
      cache: 'no-store',
      referrerPolicy: 'no-referrer',
    });
  }

  function setStatus(text, isError) {
    statusLine.textContent = text;
    statusLine.classList.toggle('error', Boolean(isError));
  }

  function showDeadLink(message) {
    oneTimeToken = '';
    valueInput.value = '';
    noteInput.value = '';
    formBlock.hidden = true;
    heading.textContent = 'Link not valid';
    setStatus(message || DEAD_LINK_TEXT, true);
  }

  function showStored(name) {
    oneTimeToken = '';
    valueInput.value = '';
    noteInput.value = '';
    formBlock.hidden = true;
    eyebrow.hidden = true;
    setStatus('', false);
    heading.textContent = 'Stored ' + name;
  }

  function showForm(name, replacesExisting, expiresInSeconds) {
    heading.textContent = name;
    replaceWarning.hidden = !replacesExisting;
    var minutes = Math.max(1, Math.round(expiresInSeconds / 60));
    finePrint.textContent = 'Goes straight into this Mac\'s Keychain. The link works once, for about ' + minutes + ' more min.';
    formBlock.hidden = false;
    setStatus('', false);
  }

  function setValueVisible(visible) {
    valueInput.classList.toggle('masked', !visible);
    toggleButton.textContent = visible ? 'Hide' : 'Show';
    toggleButton.setAttribute('aria-pressed', visible ? 'true' : 'false');
  }

  function validateLocally(value, note) {
    if (!value) return 'Type the value first.';
    if (value.length > 256 || !PRINTABLE_ASCII_PATTERN.test(value)) {
      return 'The value must be plain keyboard text (letters, digits, punctuation, spaces), up to 256 characters.';
    }
    if (note.length > 200 || !PRINTABLE_ASCII_PATTERN.test(note)) {
      return 'The note must be plain keyboard text, up to 200 characters.';
    }
    return '';
  }

  function save() {
    var value = valueInput.value;
    var note = noteInput.value;
    var problem = validateLocally(value, note);
    if (problem) {
      setStatus(problem, true);
      return;
    }
    saveButton.disabled = true;
    setStatus('Saving…', false);
    postJson('/api/secret/store', { token: oneTimeToken, value: value, note: note })
      .then(function (response) {
        value = '';
        return response.json().catch(function () { return {}; }).then(function (body) {
          if (response.status === 200 && typeof body.stored === 'string') {
            showStored(body.stored);
          } else if (response.status === 404) {
            showDeadLink();
          } else {
            setStatus(typeof body.error === 'string' ? body.error : 'Could not save. Try again.', true);
            saveButton.disabled = false;
          }
        });
      })
      .catch(function () {
        value = '';
        setStatus('Could not reach the Mac. Check the connection and try again.', true);
        saveButton.disabled = false;
      });
  }

  toggleButton.addEventListener('click', function () {
    setValueVisible(valueInput.classList.contains('masked'));
  });
  saveButton.addEventListener('click', save);
  [valueInput, noteInput].forEach(function (input) {
    input.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        save();
      }
    });
  });

  if (!oneTimeToken) {
    showDeadLink(NO_TOKEN_TEXT);
    return;
  }
  postJson('/api/secret/check', { token: oneTimeToken })
    .then(function (response) {
      if (response.status !== 200) {
        showDeadLink();
        return null;
      }
      return response.json().then(function (body) {
        showForm(body.name, body.replaces_existing === true, Number(body.expires_in_seconds) || 0);
        valueInput.focus();
      });
    })
    .catch(function () {
      heading.textContent = 'Could not reach the Mac';
      setStatus('Check the connection, then reload this page.', true);
    });
})();
