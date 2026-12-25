/*
 * Voice notes from the composer: the mic button, the recording bar, the mic-permission sheet.
 *
 * - Offered only where MediaRecorder records MP4 audio (iOS Safari 14.5+, Chromium 126+). AAC
 *   ('audio/mp4;codecs=mp4a.40.2') is asked for first: bare 'audio/mp4' makes Chromium write
 *   Opus, which the server still measures correctly but which fewer players handle. Bare
 *   'audio/mp4' is the fallback only where the AAC form is unsupported (recordingMime()).
 *   the mic shows only while the composer is empty, unlocked and has no chips (deps.canOffer()).
 * - Tap the mic: getUserMedia({audio: true}) from that tap (a home-screen app may ask
 *   again after every cold launch), then record. Tap again: stop and hand the clip to
 *   deps.onRecorded(blob, seconds, {autoSend: true}). The x, or a slide left on the bar or
 *   the button (touch), cancels. MAX_RECORDING_SECONDS (178, two under the server's 180)
 *   stops it on its own: a timeout armed at start plus the timer tick, whichever fires first,
 *   so a throttled tick cannot run the clip past the server's cap.
 * - The tracks are stopped as soon as recording ends, so the mic indicator goes off.
 * - Each start() gets a token. A getUserMedia answer that arrives after a cancel (or after a
 *   newer start) stops its own tracks at once and never records or opens the sheet, so a
 *   cancel and re-tap during the permission prompt cannot leave a live MediaStream behind.
 * - Permission refused (NotAllowedError / SecurityError) or no mic (NotFoundError): a
 *   sheet explains it, "Try again" calls getUserMedia again from that tap; a second
 *   refusal adds the Settings hint. Escape or "Not now" closes it.
 * - The page going hidden mid-recording stops it and keeps the clip in the tray
 *   (autoSend false), so nothing is lost and nothing is sent without a tap.
 *
 * deps: {form, micButton, bar, timerEl, cancelButton, sheetHost, canOffer(), onRecorded(blob, s, opts),
 *        showHint(text, tone), onStateChange()}
 */
(function () {
  'use strict';

  const RECORDING_MIME_PREFERENCE = ['audio/mp4;codecs=mp4a.40.2', 'audio/mp4'];
  const RECORDING_BLOB_TYPE = 'audio/mp4';
  const MAX_RECORDING_SECONDS = 178;
  const MIN_RECORDING_SECONDS = 0.6;
  const TIMER_TICK_MS = 250;
  const SLIDE_CANCEL_PX = 90;
  const PERMISSION_ERRORS = ['NotAllowedError', 'SecurityError', 'PermissionDeniedError'];

  // The first MP4 audio type this browser's MediaRecorder accepts, or null.
  function recordingMime() {
    if (typeof window.MediaRecorder !== 'function' || typeof MediaRecorder.isTypeSupported !== 'function') return null;
    for (const mime of RECORDING_MIME_PREFERENCE) {
      if (MediaRecorder.isTypeSupported(mime)) return mime;
    }
    return null;
  }

  function isSupported() {
    return !!navigator.mediaDevices && typeof navigator.mediaDevices.getUserMedia === 'function'
      && recordingMime() !== null;
  }

  function attach(deps) {
    const supported = isSupported();
    let phase = 'idle';            // idle | starting | recording | stopping
    let stream = null;
    let recorder = null;
    let chunks = [];
    let startedAt = 0;
    let tickTimer = null;
    let stopTimer = null;
    let startToken = 0;            // bumped by every start() and by a cancel while starting
    let refusals = 0;
    let sheet = null;
    let slide = null;
    let slideCancelledAt = -Infinity;   // a slide-cancel that ends on the mic must not also count as its tap

    function elapsedSeconds() { return startedAt ? (performance.now() - startedAt) / 1000 : 0; }

    function refresh() {
      const recording = phase === 'recording' || phase === 'stopping';
      deps.form.classList.toggle('recording', recording);
      deps.bar.hidden = !recording;
      const offer = supported && (recording || phase === 'starting' || deps.canOffer());
      deps.micButton.hidden = !offer;
      deps.micButton.classList.toggle('recording', recording);
      deps.micButton.setAttribute('aria-label', recording ? 'Stop and send voice message' : 'Record voice message');
      deps.micButton.disabled = phase === 'starting' || phase === 'stopping';
      deps.form.classList.toggle('voice-ready', offer && !recording);
      deps.onStateChange();
    }

    function paintTimer() {
      deps.timerEl.textContent = window.MineruChatMediaTray.formatDuration(Math.floor(elapsedSeconds()));
    }

    function stopTracks() {
      if (stream) stream.getTracks().forEach(function (track) { track.stop(); });
      stream = null;
    }

    function endRecording(keep, options) {
      if (phase !== 'recording') return;
      phase = 'stopping';
      window.clearInterval(tickTimer);
      window.clearTimeout(stopTimer);
      const seconds = Math.min(elapsedSeconds(), MAX_RECORDING_SECONDS);
      const activeRecorder = recorder;
      activeRecorder.onstop = function () {
        stopTracks();
        const blob = new Blob(chunks, { type: RECORDING_BLOB_TYPE });
        chunks = [];
        recorder = null;
        startedAt = 0;
        phase = 'idle';
        refresh();
        if (!keep) return;
        if (seconds < MIN_RECORDING_SECONDS || !blob.size) {
          deps.showHint('Too short to send. Tap the mic, talk, then tap again.');
          return;
        }
        deps.onRecorded(blob, seconds, options || { autoSend: true });
      };
      try { activeRecorder.stop(); } catch (_) { activeRecorder.onstop(); }
      refresh();
    }

    async function start() {
      if (phase !== 'idle' || !supported) return;
      closeSheet();
      startToken += 1;
      const myToken = startToken;
      const stillWanted = function () { return phase === 'starting' && myToken === startToken; };
      phase = 'starting';
      refresh();
      let acquired;
      try {
        acquired = await navigator.mediaDevices.getUserMedia({ audio: true });
      } catch (error) {
        if (!stillWanted()) return;   // cancelled while asking: no sheet for a request nobody is waiting on
        phase = 'idle';
        refresh();
        openSheet(error && error.name);
        return;
      }
      if (!stillWanted()) {   // cancelled (or superseded) while asking: this stream is nobody's
        acquired.getTracks().forEach(function (track) { track.stop(); });
        return;
      }
      stream = acquired;
      refusals = 0;
      try {
        recorder = new MediaRecorder(stream, { mimeType: recordingMime() });
        chunks = [];
        recorder.ondataavailable = function (event) { if (event.data && event.data.size) chunks.push(event.data); };
        recorder.start();
      } catch (_) {
        stopTracks();
        phase = 'idle';
        refresh();
        deps.showHint('Could not start recording on this device.', 'error');
        return;
      }
      startedAt = performance.now();
      phase = 'recording';
      paintTimer();
      tickTimer = window.setInterval(function () {
        paintTimer();
        if (elapsedSeconds() >= MAX_RECORDING_SECONDS) endRecording(true);
      }, TIMER_TICK_MS);
      stopTimer = window.setTimeout(function () { endRecording(true); }, MAX_RECORDING_SECONDS * 1000);
      refresh();
    }

    function cancel() {
      if (phase === 'starting') { startToken += 1; phase = 'idle'; refresh(); return; }
      endRecording(false);
    }

    // ---- permission sheet ------------------------------------------------

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text != null) node.textContent = text;
      return node;
    }

    function openSheet(errorName) {
      const noDevice = errorName === 'NotFoundError' || errorName === 'OverconstrainedError';
      if (!noDevice) refusals += 1;
      closeSheet();
      sheet = el('div', 'chat-sheet chat-mic-sheet');
      sheet.setAttribute('role', 'alertdialog');
      sheet.setAttribute('aria-labelledby', 'chat-mic-sheet-title');
      const card = el('div', 'chat-sheet-card');
      const title = el('div', 'chat-sheet-title', noDevice ? 'No microphone found' : 'Microphone is off');
      title.id = 'chat-mic-sheet-title';
      card.appendChild(title);
      card.appendChild(el('p', 'chat-sheet-text', noDevice
        ? 'Connect a microphone, then try again.'
        : 'Voice messages need the microphone. Allow it when the browser asks.'));
      if (!noDevice && refusals > 1) {
        card.appendChild(el('p', 'chat-sheet-text muted',
          'Still blocked? Turn the microphone on for this site in Settings (iPhone: Settings > Apps > Safari > Microphone), then try again.'));
      }
      const actions = el('div', 'chat-sheet-actions');
      const later = el('button', 'chat-sheet-button', 'Not now');
      later.type = 'button';
      later.addEventListener('click', closeSheet);
      const retry = el('button', 'chat-sheet-button primary', 'Try again');
      retry.type = 'button';
      retry.addEventListener('click', function () { start(); });   // a fresh tap: getUserMedia may prompt again
      actions.appendChild(later);
      actions.appendChild(retry);
      card.appendChild(actions);
      sheet.appendChild(card);
      sheet.addEventListener('click', function (event) { if (event.target === sheet) closeSheet(); });
      deps.sheetHost.appendChild(sheet);
      retry.focus({ preventScroll: true });
    }

    function closeSheet() {
      if (sheet) sheet.remove();
      sheet = null;
    }

    document.addEventListener('keydown', function (event) {
      if (sheet && event.key === 'Escape') closeSheet();
    });

    // ---- input -------------------------------------------------------------

    deps.micButton.addEventListener('pointerdown', function (event) {
      event.preventDefault();   // keep the keyboard state; the click still fires
      if (phase === 'recording') beginSlide(event);
    });
    deps.micButton.addEventListener('click', function () {
      if (performance.now() - slideCancelledAt < 600) return;
      if (phase === 'recording') endRecording(true); else if (phase === 'idle') start();
    });
    deps.cancelButton.addEventListener('pointerdown', function (event) { event.preventDefault(); });
    deps.cancelButton.addEventListener('click', cancel);
    deps.bar.addEventListener('pointerdown', function (event) {
      if (event.target.closest('button')) return;
      beginSlide(event);
    });

    // Slide-left-to-cancel (touch and pen): the bar's label follows the finger.
    function beginSlide(event) {
      if (event.pointerType === 'mouse') return;
      slide = { id: event.pointerId, startX: event.clientX };
    }
    window.addEventListener('pointermove', function (event) {
      if (!slide || event.pointerId !== slide.id || phase !== 'recording') return;
      const dx = Math.min(0, event.clientX - slide.startX);
      deps.bar.style.setProperty('--slide', dx + 'px');
      if (dx < -SLIDE_CANCEL_PX) {
        slide = null;
        slideCancelledAt = performance.now();
        deps.bar.style.removeProperty('--slide');
        cancel();
      }
    });
    function endSlide(event) {
      if (!slide || event.pointerId !== slide.id) return;
      deps.bar.style.removeProperty('--slide');
      slide = null;
    }
    window.addEventListener('pointerup', endSlide);
    window.addEventListener('pointercancel', endSlide);

    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'hidden') {
        if (phase === 'recording') endRecording(true, { autoSend: false });
        else if (phase === 'starting') cancel();
      }
    });

    refresh();
    return {
      refresh: refresh,
      isRecording: function () { return phase !== 'idle'; },
      // Leaving the view: a recording in progress is discarded, the sheet closes.
      leave: function () { closeSheet(); cancel(); },
      supported: supported,
    };
  }

  window.MineruChatVoice = { attach, isSupported, recordingMime, MAX_RECORDING_SECONDS };
})();
