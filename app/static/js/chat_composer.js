/*
 * Chat composer: the text field, the passphrase field (lock mode), and the
 * one round action button that is Send, or Stop while a turn runs and the
 * field is empty.
 *
 * Emits: onSend(text), onUnlock(passphrase), onStop().
 *
 * - Enter sends on a fine pointer (desktop); on touch, Enter is a newline and
 *   the button sends. IME composition never sends.
 * - The button swallows pointerdown so tapping it does not blur the field:
 *   the iOS keyboard stays up between messages, like a native messenger.
 * - The passphrase field is type=password, its value is read once and
 *   cleared in the same tick, never echoed or kept.
 * - A lock-mode switch (either way) NEVER moves focus to the other field: the
 *   focused field is blurred, so keystrokes meant for one channel cannot land in
 *   the other. The passphrase field is cleared; a message draft is kept hidden
 *   (never sent as a passphrase). Submit (Enter or the button) is refused for
 *   MODE_SWITCH_GUARD_MS after any switch, so an Enter or tap already on its way
 *   does not send; the owner focusing a field again lifts it (a deliberate act).
 */
(function () {
  'use strict';

  const MAX_TEXT_CHARS = 8000;
  const MAX_FIELD_HEIGHT_PX = 168;
  const MODE_SWITCH_GUARD_MS = 2000;

  function attach(nodes, callbacks) {
    const { form, input, pass, button, hint } = nodes;
    let locked = false;
    let turnActive = false;
    let stopping = false;
    let switchedAt = 0;   // ms of the last lock-mode switch (0: none yet)
    let guardTimer = null;

    function inSwitchGuard() {
      return switchedAt !== 0 && Date.now() - switchedAt < MODE_SWITCH_GUARD_MS;
    }

    function fineKeyboard() {
      return window.matchMedia('(hover: hover) and (pointer: fine)').matches;
    }

    function autoGrow() {
      input.style.height = 'auto';
      input.style.height = Math.min(input.scrollHeight, MAX_FIELD_HEIGHT_PX) + 'px';
    }

    function showHint(text, tone) {
      hint.textContent = text || '';
      hint.hidden = !text;
      hint.classList.toggle('error', tone === 'error');
    }

    function refreshButton() {
      const showStop = !locked && turnActive && !input.value.trim();
      button.classList.toggle('stop', showStop);
      button.setAttribute('aria-label', showStop ? 'Stop' : (locked ? 'Unlock' : 'Send'));
      const empty = locked ? !pass.value : !input.value.trim();
      button.disabled = showStop ? stopping : (empty || inSwitchGuard());
    }

    function submit() {
      if (inSwitchGuard()) return;   // the mode just changed under the owner's fingers
      if (locked) {
        const passphrase = pass.value;
        pass.value = '';
        refreshButton();
        if (passphrase) callbacks.onUnlock(passphrase);
        return;
      }
      if (button.classList.contains('stop')) {
        stopping = true;
        refreshButton();
        callbacks.onStop();
        return;
      }
      const text = input.value;
      if (!text.trim()) return;
      if (text.length > MAX_TEXT_CHARS) {
        showHint('Too long to send (' + MAX_TEXT_CHARS.toLocaleString() + ' characters max).', 'error');
        return;
      }
      input.value = '';
      autoGrow();
      showHint('');
      refreshButton();
      callbacks.onSend(text);
    }

    form.addEventListener('submit', function (event) {
      event.preventDefault();
      submit();
    });
    button.addEventListener('pointerdown', function (event) { event.preventDefault(); });
    input.addEventListener('input', function () {
      autoGrow();
      if (hint.classList.contains('error')) showHint('');
      refreshButton();
    });
    pass.addEventListener('input', refreshButton);
    // Focus is never handed over on a switch, so a focus after one is the owner's own choice.
    [input, pass].forEach(function (field) {
      field.addEventListener('focus', function () {
        if (!inSwitchGuard()) return;
        switchedAt = 0;
        refreshButton();
      });
    });
    input.addEventListener('keydown', function (event) {
      if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return;
      if (!fineKeyboard()) return;
      event.preventDefault();
      submit();
    });

    function setLocked(isLocked) {
      if (locked === isLocked) return;
      const focused = document.activeElement;
      if (focused === input || focused === pass) focused.blur();   // never hand focus to the other field
      locked = isLocked;
      input.hidden = locked;
      pass.hidden = !locked;
      pass.value = '';
      form.classList.toggle('locked', locked);
      showHint('');
      if (!locked) autoGrow(); // a draft kept through the lock needs its height back
      switchedAt = Date.now();
      window.clearTimeout(guardTimer);
      guardTimer = window.setTimeout(refreshButton, MODE_SWITCH_GUARD_MS + 50);
      refreshButton();
    }

    function setTurnActive(active) {
      turnActive = active;
      if (!active) stopping = false;
      refreshButton();
    }

    function setEnabled(enabled) {
      form.hidden = !enabled;
    }

    // A send refused because the session is locked comes back as a draft, ahead of anything typed since.
    function restoreDraft(text) {
      input.value = input.value ? text + '\n' + input.value : text;
      if (!locked) autoGrow();
      refreshButton();
    }

    refreshButton();
    return {
      setLocked, setTurnActive, setEnabled, showHint, restoreDraft,
      stopFailed: function () { stopping = false; refreshButton(); },
      focusIfDesktop: function () { if (fineKeyboard()) (locked ? pass : input).focus(); },
      fields: [input, pass],
    };
  }

  window.MineruChatComposer = { attach };
})();
