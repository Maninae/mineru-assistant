/*
 * Chat rendering for attachments: owner rows with `meta.attachments`, outbound
 * `media` events, the voice-note player and its transcript line.
 *
 * - Every attachment is re-validated here (media_id regex, kind from a fixed set,
 *   finite numbers), whether it came from the log or from this page's own upload.
 * - Media load from /api/chat/media/<id>; an optimistic row uses its local blob URL.
 *   A load error is retried twice (the server answers 503 while its media-stream cap
 *   is full, and an element cannot tell that from a 404); after that the item swaps in
 *   an "Expired" placeholder (the server answers 404 once an item expired).
 * - Captions, file names and transcripts go in via textContent only.
 * - Transcripts: a `notice` with meta.transcript {client_msg_id, text | null, failed}
 *   lands on the voice row with that id (applyTranscript). It may arrive before the
 *   row is built (a reload's batch keeps log order, but a resend can race), so it is
 *   kept in a map either way. A voice row without one says "Transcribing…" only while
 *   it is recent; old history rows simply show nothing. A long transcript is clamped to
 *   TRANSCRIPT_CLAMP_LINES with a more / less button (a sibling, so the slot's text stays
 *   exactly the transcript).
 * - Long-press and reply swipe (chat_bubble_actions.js) work on media rows because the
 *   photo grid and the video wrapper carry `.chat-bubble chat-media-bubble`. Each media
 *   bubble sets mineruCopySource (the caption, or '' so Copy is hidden) and
 *   mineruQuoteSource ("Photo" / "3 photos" / "Video", plus the caption). The engaged
 *   long-press cancels the follow-up click, so the viewer does not also open.
 */
(function () {
  'use strict';

  const R = () => window.MineruChatRender;
  const MEDIA_ID_PATTERN = /^[0-9a-f]{24}$/;
  const KINDS = ['photo', 'video', 'voice', 'document'];
  const TRANSCRIBING_WINDOW_SECONDS = 10 * 60;
  const DEFAULT_PHOTO_ASPECT = 4 / 3;
  const SCRUBBER_STEPS = 1000;
  const TRANSCRIPT_CLAMP_LINES = 4;   // mirrored by -webkit-line-clamp in chat_media.css

  const transcripts = new Map();   // client_msg_id -> {text, failed}
  const transcriptSlots = new Map(); // client_msg_id -> element under the voice bubble

  function el(tag, className, text) { return R().el(tag, className, text); }

  function finiteOrNull(value) {
    return typeof value === 'number' && isFinite(value) && value > 0 ? value : null;
  }

  function mediaUrl(mediaId) { return '/api/chat/media/' + mediaId; }

  // Keeps only well-formed entries; returns [] for anything else.
  function normalizeAttachments(list) {
    if (!Array.isArray(list)) return [];
    return list.filter(function (item) {
      return item && typeof item === 'object' && typeof item.media_id === 'string'
        && MEDIA_ID_PATTERN.test(item.media_id) && KINDS.indexOf(item.kind) !== -1;
    }).map(function (item) {
      return {
        media_id: item.media_id,
        kind: item.kind,
        size: finiteOrNull(item.size),
        width: finiteOrNull(item.width),
        height: finiteOrNull(item.height),
        duration_s: finiteOrNull(item.duration_s),
        name: typeof item.name === 'string' ? item.name : null,
        previewUrl: typeof item.previewUrl === 'string' && item.previewUrl.indexOf('blob:') === 0 ? item.previewUrl : null,
      };
    });
  }

  function sourceFor(item) { return item.previewUrl || mediaUrl(item.media_id); }

  const MEDIA_RETRY_DELAYS_MS = [1200, 3500];
  const MEDIA_RETRY_JITTER_MS = 600;

  // Sets `src + suffix`; a server URL that fails is retried with a fresh query, then onGiveUp runs once.
  function loadMedia(mediaEl, src, suffix, onGiveUp) {
    let attempt = 0;
    mediaEl.addEventListener('error', function () {
      if (src.indexOf('/api/') === 0 && attempt < MEDIA_RETRY_DELAYS_MS.length) {
        const delay = MEDIA_RETRY_DELAYS_MS[attempt] + Math.random() * MEDIA_RETRY_JITTER_MS;
        attempt += 1;
        setTimeout(function () { mediaEl.src = src + '?retry=' + attempt + suffix; }, delay);
        return;
      }
      onGiveUp();
    });
    mediaEl.src = src + suffix;
  }

  function buildExpired(label) {
    const box = el('div', 'chat-media-expired');
    box.appendChild(el('span', 'chat-media-expired-label', label || 'Expired'));
    return box;
  }

  // ---- photos --------------------------------------------------------------

  function buildPhotoGrid(photos) {
    const count = Math.min(photos.length, 10);
    const grid = el('div', 'chat-bubble chat-media-bubble chat-photo-grid');
    grid.dataset.count = String(count);
    const sources = photos.slice(0, count).map(sourceFor);
    photos.slice(0, count).forEach(function (photo, index) {
      const tile = el('button', 'chat-photo-tile');
      tile.type = 'button';
      tile.setAttribute('aria-label', count > 1 ? 'Photo ' + (index + 1) + ' of ' + count : 'Photo');
      if (count === 1) {
        const aspect = photo.width && photo.height ? photo.width / photo.height : DEFAULT_PHOTO_ASPECT;
        tile.style.aspectRatio = String(Math.min(Math.max(aspect, 0.5), 2));
      }
      const img = el('img', 'chat-photo-img');
      img.alt = '';
      img.decoding = 'async';
      img.draggable = false;
      loadMedia(img, sources[index], '', function () {
        tile.classList.add('expired');
        tile.disabled = true;
        img.remove();
        tile.appendChild(buildExpired());
      });
      tile.appendChild(img);
      tile.addEventListener('click', function () {
        if (tile.classList.contains('expired')) return;
        const live = [];
        let start = 0;
        grid.querySelectorAll('.chat-photo-tile').forEach(function (other, otherIndex) {
          if (other.classList.contains('expired')) return;
          if (otherIndex === index) start = live.length;
          live.push(sources[otherIndex]);
        });
        window.MineruChatMediaViewer.open(live, start);
      });
      grid.appendChild(tile);
    });
    return grid;
  }

  // ---- video ---------------------------------------------------------------

  function buildVideo(item) {
    const wrap = el('div', 'chat-bubble chat-media-bubble chat-video');
    if (item.width && item.height) wrap.style.aspectRatio = String(item.width / item.height);
    const video = el('video', 'chat-video-el');
    video.controls = true;
    video.preload = 'metadata';
    video.setAttribute('playsinline', '');
    video.addEventListener('loadedmetadata', function () {
      if (video.videoWidth && video.videoHeight) wrap.style.aspectRatio = String(video.videoWidth / video.videoHeight);
    });
    // The #t fragment (never sent to the server) makes iOS paint the first frame instead of black.
    loadMedia(video, sourceFor(item), '#t=0.1', function () {
      video.remove();
      wrap.classList.add('expired');
      wrap.appendChild(buildExpired());
    });
    wrap.appendChild(video);
    return wrap;
  }

  // ---- documents -----------------------------------------------------------

  function buildDocument(item) {
    const bubble = el('div', 'chat-bubble owner-bubble chat-doc');
    bubble.appendChild(el('span', 'chat-doc-icon', '📄'));
    const text = el('span', 'chat-doc-text');
    text.appendChild(el('span', 'chat-doc-name', item.name || 'Document'));
    text.appendChild(el('span', 'chat-doc-size', window.MineruChatMediaTray.formatSize(item.size)));
    bubble.appendChild(text);
    return bubble;
  }

  // ---- voice ---------------------------------------------------------------

  const players = new Set();

  function buildVoice(item) {
    const fmt = window.MineruChatMediaTray.formatDuration;
    const bubble = el('div', 'chat-bubble owner-bubble chat-voice');
    const audio = el('audio');
    audio.preload = 'metadata';
    const play = el('button', 'chat-voice-play');
    play.type = 'button';
    play.setAttribute('aria-label', 'Play voice message');
    const scrubber = el('input', 'chat-voice-scrubber');
    scrubber.type = 'range';
    scrubber.min = '0';
    scrubber.max = String(SCRUBBER_STEPS);
    scrubber.value = '0';
    scrubber.setAttribute('aria-label', 'Position');
    const time = el('span', 'chat-voice-time', fmt(item.duration_s || 0));
    let dragging = false;

    // MediaRecorder MP4 often reports duration Infinity: the sidecar's value is the fallback.
    function duration() {
      return isFinite(audio.duration) && audio.duration > 0 ? audio.duration : (item.duration_s || 0);
    }
    function paint() {
      const total = duration();
      bubble.classList.toggle('playing', !audio.paused);
      play.setAttribute('aria-label', audio.paused ? 'Play voice message' : 'Pause voice message');
      if (!dragging) scrubber.value = String(total ? Math.round(audio.currentTime / total * SCRUBBER_STEPS) : 0);
      time.textContent = fmt(audio.paused && !audio.currentTime ? total : audio.currentTime);
      scrubber.style.setProperty('--progress', (Number(scrubber.value) / SCRUBBER_STEPS * 100).toFixed(1) + '%');
    }
    play.addEventListener('click', function () {
      if (bubble.classList.contains('expired')) return;
      if (audio.paused) {
        players.forEach(function (other) { if (other !== audio) other.pause(); });
        audio.play().catch(function () { paint(); });
      } else {
        audio.pause();
      }
    });
    scrubber.addEventListener('input', function () {
      dragging = true;
      const total = duration();
      if (total) audio.currentTime = Number(scrubber.value) / SCRUBBER_STEPS * total;
      paint();
    });
    scrubber.addEventListener('change', function () { dragging = false; paint(); });
    ['play', 'pause', 'timeupdate', 'loadedmetadata', 'durationchange'].forEach(function (name) {
      audio.addEventListener(name, paint);
    });
    audio.addEventListener('ended', function () { audio.currentTime = 0; paint(); });
    loadMedia(audio, sourceFor(item), '', function () {
      bubble.classList.add('expired');
      scrubber.disabled = true;
      time.textContent = 'Expired';
    });
    players.add(audio);
    bubble.appendChild(play);
    bubble.appendChild(scrubber);
    bubble.appendChild(time);
    bubble.appendChild(audio);
    paint();
    return bubble;
  }

  function paintTranscript(slot, entry, recent) {
    slot.classList.remove('pending', 'failed', 'expanded');
    const hasText = !!(entry && typeof entry.text === 'string' && entry.text.trim());
    if (slot.mineruVoiceBubble) setVoiceActionSources(slot.mineruVoiceBubble, hasText ? entry.text : '');
    if (hasText) {
      slot.textContent = entry.text;
      slot.hidden = false;
    } else if (entry && entry.failed) {
      slot.textContent = 'Couldn\u2019t transcribe';
      slot.classList.add('failed');
      slot.hidden = false;
    } else if (recent) {
      slot.textContent = 'Transcribing\u2026';
      slot.classList.add('pending');
      slot.hidden = false;
    } else {
      slot.hidden = true;
    }
    if (slot.mineruToggle) refreshTranscriptToggle(slot);
  }

  // Shows "more" only while the clamped text actually overflows its 4 lines.
  function refreshTranscriptToggle(slot) {
    const toggle = slot.mineruToggle;
    const expanded = slot.classList.contains('expanded');
    const clampable = !slot.hidden && !slot.classList.contains('pending') && !slot.classList.contains('failed');
    slot.classList.toggle('clamped', clampable && !expanded);
    const overflows = clampable && (expanded || slot.scrollHeight > slot.clientHeight + 1);
    toggle.hidden = !overflows;
    toggle.textContent = expanded ? 'less' : 'more';
    toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
  }

  function buildTranscriptToggle(slot) {
    const toggle = el('button', 'chat-transcript-toggle', 'more');
    toggle.type = 'button';
    toggle.hidden = true;
    toggle.addEventListener('click', function () {
      slot.classList.toggle('expanded');
      refreshTranscriptToggle(slot);
    });
    slot.mineruToggle = toggle;
    // Layout (first attach, width change, font load) decides whether the text overflows.
    if (window.ResizeObserver) new ResizeObserver(function () { refreshTranscriptToggle(slot); }).observe(slot);
    return toggle;
  }

  // Long-press Copy / Quote for a voice bubble: the transcript when there is one.
  function setVoiceActionSources(bubble, transcriptText) {
    bubble.mineruSelectable = false;
    bubble.mineruCopySource = transcriptText;
    bubble.mineruQuoteSource = transcriptText ? 'Voice message: ' + transcriptText : 'Voice message';
  }

  function buildTranscriptSlot(clientMsgId, tsSeconds, voiceBubble) {
    const slot = el('div', 'chat-transcript');
    slot.setAttribute('aria-label', 'Transcript');
    slot.mineruVoiceBubble = voiceBubble;
    const recent = Date.now() / 1000 - (tsSeconds || 0) < TRANSCRIBING_WINDOW_SECONDS;
    if (clientMsgId) transcriptSlots.set(clientMsgId, slot);
    paintTranscript(slot, clientMsgId ? transcripts.get(clientMsgId) : null, recent);
    return slot;
  }

  // meta.transcript from a notice event.
  function applyTranscript(transcript) {
    if (!transcript || typeof transcript !== 'object' || typeof transcript.client_msg_id !== 'string') return;
    const entry = {
      text: typeof transcript.text === 'string' ? transcript.text : null,
      failed: transcript.failed === true || transcript.text === null,
    };
    transcripts.set(transcript.client_msg_id, entry);
    const slot = transcriptSlots.get(transcript.client_msg_id);
    if (slot) paintTranscript(slot, entry, true);
  }

  // ---- rows ----------------------------------------------------------------

  function buildCaption(text, side) {
    const bubble = el('div', 'chat-bubble ' + (side === 'owner' ? 'owner-bubble' : 'assistant-bubble') + ' chat-caption');
    bubble.textContent = text;
    return bubble;
  }

  // Long-press Copy copies the caption (Copy hidden without one); Quote names the media.
  function setMediaActionSources(bubble, label, caption) {
    bubble.mineruSelectable = false;   // no text of its own; the caption bubble offers Select text
    const text = typeof caption === 'string' && caption.trim() ? caption : '';
    bubble.mineruCopySource = text;
    bubble.mineruQuoteSource = text ? label + ': ' + text : label;
  }

  function photoLabel(count) { return count > 1 ? count + ' photos' : 'Photo'; }

  // Owner row for a message with attachments (all one kind; only photos come in more than one).
  function buildOwnerMediaRow(text, tsSeconds, rawAttachments, clientMsgId) {
    const attachments = normalizeAttachments(rawAttachments);
    const row = el('div', 'chat-row owner has-media');
    const kind = attachments.length ? attachments[0].kind : null;
    if (kind === 'photo') {
      const grid = buildPhotoGrid(attachments.filter(function (a) { return a.kind === 'photo'; }));
      setMediaActionSources(grid, photoLabel(Number(grid.dataset.count)), text);
      row.appendChild(grid);
    } else if (kind === 'video') {
      const video = buildVideo(attachments[0]);
      setMediaActionSources(video, 'Video', text);
      row.appendChild(video);
    } else if (kind === 'document') row.appendChild(buildDocument(attachments[0]));
    else if (kind === 'voice') {
      const voice = buildVoice(attachments[0]);
      setVoiceActionSources(voice, '');
      const slot = buildTranscriptSlot(clientMsgId, tsSeconds, voice);
      row.appendChild(voice);
      row.appendChild(slot);
      row.appendChild(buildTranscriptToggle(slot));
    }
    if (text && text.trim()) row.appendChild(buildCaption(text, 'owner'));
    row.appendChild(R().buildMeta(tsSeconds));
    return row;
  }

  // An outbound `media` event (a delivery script's photo or video), assistant side.
  function buildMediaEventRow(event, tsSeconds) {
    const meta = event.meta || {};
    const row = el('div', 'chat-row assistant has-media');
    const item = normalizeAttachments([{ media_id: meta.media_id, kind: meta.kind, width: meta.width, height: meta.height,
      size: meta.size }])[0];
    if (!item || (item.kind !== 'photo' && item.kind !== 'video')) {
      row.appendChild(buildExpired('Attachment unavailable'));
    } else {
      const media = item.kind === 'photo' ? buildPhotoGrid([item]) : buildVideo(item);
      setMediaActionSources(media, item.kind === 'photo' ? 'Photo' : 'Video', event.body);
      row.appendChild(media);
    }
    if (typeof event.body === 'string' && event.body.trim()) row.appendChild(buildCaption(event.body, 'assistant'));
    row.appendChild(R().buildMeta(tsSeconds));
    return row;
  }

  window.MineruChatMediaRender = {
    buildOwnerMediaRow, buildMediaEventRow, applyTranscript, normalizeAttachments, mediaUrl,
  };
})();
