/*
 * Chat composer: the text field, the passphrase field (lock mode), and the
 * one round action button that is Send, or Stop while a turn runs and the
 * field is empty.
 *
 * Emits: onSend(text), onUnlock(passphrase), onStop(), and (media hook) onSendAttachments(text).
 *
 * Media hook: callbacks.attachments = {count(), ready()} (chat_media.js). With chips in
 * the tray the button is Send (never Stop), enabled once every chip uploaded, and the
 * text, which may be empty, is the caption: submit calls onSendAttachments(text).
 *
 * - Enter sends on a fine pointer (desktop); on touch, Enter is a newline and
 *   the button sends. IME composition never sends.
 * - The button swallows pointerdown so tapping it does not blur the field:
 *   the iOS keyboard stays up between messages, like a native messenger.
 * - The passphrase field is type=password, its value is read once and
 *   cleared in the same tick, never echoed or kept.
 * - Both fields stay disabled until the FIRST lock report (the owner cannot know
 *   the mode before it). That report only sets the mode: it is not a switch, so
 *   the first passphrase typed right after page load is accepted, and the
 *   desktop focus asked for at open (focusIfDesktop) happens only after it.
 * - A report from the on-device cache (setLocked(x, {provisional: true})) is a first
 *   report too, so Owen can type at once; but while it is provisional, Unlock and Stop
 *   are refused (a passphrase or a pause is never sent on a cached state), and Send
 *   relies on the server's 423 if the session is in fact locked. The first live report
 *   ends it: the same mode just confirms, a different one is a switch (below).
 * - A later lock-mode switch (either way) NEVER moves focus to the other field:
 *   the focused field is blurred, the passphrase field is cleared, a message
 *   draft is kept hidden (never sent as a passphrase). For MODE_SWITCH_GUARD_MS
 *   the newly shown field is disabled (a click cannot focus it, keystrokes land
 *   nowhere) with a one-line hint, and Send/Unlock is refused. Stop is never
 *   guarded: stopping a turn is always safe.
 */
(function () {
  'use strict';

  const MAX_TEXT_CHARS = 8000;
  const MAX_FIELD_HEIGHT_PX = 126;   // 5 lines of 22px plus padding, then the field scrolls
  const MODE_SWITCH_GUARD_MS = 2000;

  function attach(nodes, callbacks) {
    const { form, input, pass, button, hint } = nodes;
    let locked = false;
    let turnActive = false;
    let stopping = false;
    let switchedAt = 0;   // performance.now() of the last lock-mode switch (0: none yet)
    let guardTimer = null;
    let lockKnown = false;   // set by the first lock report
    let provisional = false; // the mode came from the on-device cache, not yet from the server
    let focusWanted = false; // focusIfDesktop() asked before the first report
    let guardHint = '';
    input.disabled = true;
    pass.disabled = true;

    function inSwitchGuard() {
      // Monotonic: a wall clock stepped back inside the guard must not leave Send stuck.
      return switchedAt !== 0 && performance.now() - switchedAt < MODE_SWITCH_GUARD_MS;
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

    // [media hook] chips waiting in the tray (0 while locked: the button is Unlock then).
    function attachmentCount() {
      return !locked && callbacks.attachments ? callbacks.attachments.count() : 0;
    }

    function refreshButton() {
      const chips = attachmentCount();
      const showStop = !locked && turnActive && !input.value.trim() && !chips;
      button.classList.toggle('stop', showStop);
      button.setAttribute('aria-label', showStop ? 'Stop' : (locked ? 'Unlock' : 'Send'));
      const empty = locked ? !pass.value : (!input.value.trim() && !chips);
      const uploading = chips > 0 && !callbacks.attachments.ready();
      const unconfirmed = provisional && (locked || showStop);   // no passphrase or pause on a cached state
      button.disabled = showStop ? (stopping || unconfirmed) : (empty || uploading || inSwitchGuard() || unconfirmed);
    }

    function submit() {
      if (!locked && button.classList.contains('stop')) {   // Stop passes the guard and needs no lock report
        if (provisional) return;   // ...but not a cached one: a turn shown from cache may be long over
        stopping = true;
        refreshButton();
        callbacks.onStop();
        return;
      }
      if (!lockKnown) return;
      if (inSwitchGuard()) return;   // the mode just changed under the owner's fingers
      if (locked) {
        if (provisional) return;   // the passphrase waits for the server to confirm the lock
        const passphrase = pass.value;
        pass.value = '';
        refreshButton();
        if (passphrase) callbacks.onUnlock(passphrase);
        return;
      }
      const text = input.value;
      const chips = attachmentCount();   // [media hook]
      if (!text.trim() && !chips) return;
      if (text.length > MAX_TEXT_CHARS) {
        showHint('Too long to send (' + MAX_TEXT_CHARS.toLocaleString() + ' characters max).', 'error');
        return;
      }
      if (chips && !callbacks.attachments.ready()) return;
      input.value = '';
      autoGrow();
      showHint('');
      refreshButton();
      if (chips) callbacks.onSendAttachments(text.trim() ? text : ''); else callbacks.onSend(text);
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
    input.addEventListener('keydown', function (event) {
      if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return;
      if (!fineKeyboard()) return;
      event.preventDefault();
      submit();
    });

    function showMode() {
      input.hidden = locked;
      pass.hidden = !locked;
      form.classList.toggle('locked', locked);
      if (!locked) autoGrow(); // a draft kept through the lock needs its height back
    }

    function endGuard() {
      input.disabled = false;
      pass.disabled = false;
      if (guardHint && hint.textContent === guardHint) showHint('');
      guardHint = '';
      refreshButton();
    }

    // The first report sets the mode without a guard; later changes are switches.
    // options.provisional: the report came from the on-device cache (see the header).
    function setLocked(isLocked, options) {
      const fromCache = !!(options && options.provisional);
      if (!fromCache && provisional) {
        provisional = false;
        if (locked === isLocked) { refreshButton(); return; }   // the server agrees with the cache
      }
      if (!lockKnown) {
        lockKnown = true;
        provisional = fromCache;
        locked = isLocked;
        showMode();
        input.disabled = false;
        pass.disabled = false;
        refreshButton();
        if (focusWanted && fineKeyboard()) (locked ? pass : input).focus();
        focusWanted = false;
        return;
      }
      if (locked === isLocked) return;
      const focused = document.activeElement;
      if (focused === input || focused === pass) focused.blur();   // never hand focus to the other field
      locked = isLocked;
      pass.value = '';
      input.disabled = true;   // the newly shown field cannot take focus or text during the guard
      pass.disabled = true;
      showMode();
      guardHint = locked ? 'Locked. The passphrase field opens in a moment.' : 'Unlocked. The message field opens in a moment.';
      showHint(guardHint);
      switchedAt = performance.now() || 1;
      window.clearTimeout(guardTimer);
      guardTimer = window.setTimeout(endGuard, MODE_SWITCH_GUARD_MS + 50);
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
      refresh: refreshButton,   // [media hook] the tray changed
      stopFailed: function () { stopping = false; refreshButton(); },
      focusIfDesktop: function () {
        if (!lockKnown) { focusWanted = true; return; }
        if (fineKeyboard() && !inSwitchGuard()) (locked ? pass : input).focus();
      },
      lockKnown: function () { return lockKnown; },
      isProvisional: function () { return provisional; },
      isEmpty: function () { return !input.value.trim() && !pass.value; },
      fields: [input, pass],
    };
  }

  window.MineruChatComposer = { attach };
})();
