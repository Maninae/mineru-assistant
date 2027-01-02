/*
 * Chat rendering for attachments: owner rows with `meta.attachments`, outbound
 * `media` events, the voice-note player and its transcript line.
 *
 * - Every attachment is re-validated here (media_id regex, kind from a fixed set,
 *   finite numbers), whether it came from the log or from this page's own upload.
 * - Media load through chat_media_queue.js, from the media id only: photos through its
 *   fetch queue (near view first, a busy server is retried, only a 404 means "Expired"),
 *   video when near view, audio on play. An optimistic row shows this page's own
 *   preview, which the queue finds by media id; a URL in event data is never used.
 * - Captions, file names and transcripts go in via textContent only.
 * - Transcripts: a `notice` with meta.transcript {client_msg_id, text | null, failed}
 *   lands on the voice row with that id (applyTranscript). It may arrive before the
 *   row is built (a reload's batch keeps log order, but a resend can race), so it is
 *   kept in a map either way. A voice row without one says "Transcribing…" only while
 *   it is recent (TRANSCRIBING_WINDOW_SECONDS, ended by a one-shot timer if nothing comes)
 *   and not marked undelivered (`meta.undelivered` for its id: the agent never got it, so
 *   no transcript is coming; `meta.delivered` brings it back); old history rows show
 *   nothing. A long transcript is clamped to
 *   TRANSCRIPT_CLAMP_LINES with a more / less button (a sibling, so the slot's text stays
 *   exactly the transcript). Line breaks and whitespace runs collapse to single spaces
 *   (whisper's one-segment-per-line output), so the text reads and copies as one paragraph.
 * - Photos and videos sit in one rounded card with their caption (buildMediaCard); a single
 *   photo's box keeps its aspect between 4:5 and 3:1 and the photo is never cropped: one that does
 *   not fit is shown whole over a blurred copy of itself (letterbox). Grid tiles crop, except a
 *   photo that would lose more than half of itself in its tile.
 * - Long-press (chat_bubble_actions.js) works on media rows because the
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
  // A single photo's box keeps the photo's own aspect between 4:5 and 3:1, so a portrait screenshot
  // cannot push the conversation off screen. A single photo is never cropped: one that does not fit
  // its box (taller than 4:5, wider than 3:1) is shown whole over a blurred copy of itself (the
  // letterbox, Telegram style); inside the small tolerance it is simply contained.
  const SINGLE_PHOTO_MIN_ASPECT = 4 / 5;
  const SINGLE_PHOTO_MAX_ASPECT = 3;
  const ASPECT_EPSILON = 0.02;
  // Grid tiles crop (cover) unless the photo would lose more than half of its height or width in
  // its tile: then the letterbox.
  const GRID_LETTERBOX_BELOW_FILL = 1 / 2;

  // Each grid tile's aspect, mirroring chat_media.css (.chat-photo-grid[data-count=...] rules):
  // square, except the first of 3 (2:1) and the 3:2 tiles of a short last row (5, 7, 8, 10 photos).
  function gridTileAspect(count, index) {
    if (count === 3 && index === 0) return 2;
    const wideTail = { 5: 2, 7: 4, 8: 2, 10: 4 }[count] || 0;
    return index >= count - wideTail ? 3 / 2 : 1;
  }

  // Share of the photo a cover fit keeps visible (1 = nothing cropped).
  function coverFill(photoAspect, boxAspect) {
    return Math.min(photoAspect / boxAspect, boxAspect / photoAspect);
  }

  // Letterbox: the photo whole (contain) above a blurred, scaled cover copy that fills the sides.
  // The copy reuses the photo's own blob URL once it has loaded (chat_media_queue.js mirrorPhoto: no
  // second fetch, never a URL from event data), and the blur is static, so it paints once.
  function letterbox(tile, img) {
    if (tile.classList.contains('letterbox')) return;
    tile.classList.add('letterbox');
    const backdrop = el('img', 'chat-photo-backdrop');
    backdrop.alt = '';
    backdrop.setAttribute('aria-hidden', 'true');
    backdrop.decoding = 'async';
    backdrop.draggable = false;
    tile.insertBefore(backdrop, img);
    Q().mirrorPhoto(img, backdrop);
  }
  const SCRUBBER_STEPS = 1000;
  const TRANSCRIPT_CLAMP_LINES = 4;   // mirrored by -webkit-line-clamp in chat_media.css

  const transcripts = new Map();   // client_msg_id -> {text, failed}
  const transcriptSlots = new Map(); // client_msg_id -> element under the voice bubble
  const undeliveredVoice = new Set(); // client_msg_ids whose latest marker says the agent does not have them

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
      };
    });
  }

  function Q() { return window.MineruChatMediaQueue; }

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
    const images = [];
    photos.slice(0, count).forEach(function (photo, index) {
      const tile = el('button', 'chat-photo-tile');
      tile.type = 'button';
      tile.setAttribute('aria-label', count > 1 ? 'Photo ' + (index + 1) + ' of ' + count : 'Photo');
      const aspect = photo.width && photo.height ? photo.width / photo.height : null;
      const img = el('img', 'chat-photo-img');
      img.alt = '';
      img.decoding = 'async';
      img.draggable = false;
      images.push(img);
      tile.appendChild(img);
      if (count === 1) {
        // Known before the image loads, so the row never jumps (fast start, appear motion).
        const boxAspect = Math.min(Math.max(aspect || DEFAULT_PHOTO_ASPECT, SINGLE_PHOTO_MIN_ASPECT), SINGLE_PHOTO_MAX_ASPECT);
        tile.style.aspectRatio = String(boxAspect);
        if (aspect !== null && Math.abs(aspect - boxAspect) > ASPECT_EPSILON) letterbox(tile, img);
        if (aspect === null) {
          // No stored size: the box stays put; a photo that turns out not to fit it gets the letterbox.
          img.addEventListener('load', function () {
            if (img.naturalWidth && Math.abs(img.naturalWidth / img.naturalHeight - boxAspect) > ASPECT_EPSILON) {
              letterbox(tile, img);
            }
          });
        }
      } else if (aspect !== null) {
        const tileAspect = gridTileAspect(count, index);
        if (coverFill(aspect, tileAspect) < GRID_LETTERBOX_BELOW_FILL) letterbox(tile, img);
        else if (aspect < tileAspect) img.classList.add('tall');   // a mild crop keeps the top: screenshots read top down
      }
      Q().loadPhoto(img, photo.media_id, tile, { onExpired: function () {
        if (tile.classList.contains('expired')) return;
        tile.classList.add('expired');
        tile.disabled = true;
        tile.classList.remove('letterbox');
        tile.querySelectorAll('.chat-photo-backdrop').forEach(function (node) { node.remove(); });
        img.remove();
        tile.appendChild(buildExpired());
      } });
      tile.addEventListener('click', function () {
        if (tile.classList.contains('expired')) return;
        const live = [];
        let start = 0;
        grid.querySelectorAll('.chat-photo-tile').forEach(function (other, otherIndex) {
          if (other.classList.contains('expired')) return;
          if (otherIndex === index) start = live.length;
          live.push(Q().currentSource(images[otherIndex], photos[otherIndex].media_id));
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
    wrap.appendChild(video);
    // The #t fragment (never sent to the server) makes iOS paint the first frame instead of black.
    function giveUp(label) {
      if (wrap.classList.contains('expired')) return;
      video.remove();
      wrap.classList.add('expired');
      wrap.appendChild(buildExpired(label));
    }
    Q().loadVideo(video, item.media_id, wrap, '#t=0.1', {
      onExpired: function () { giveUp(); },
      onFailed: function () { giveUp('Can\u2019t play'); },
    });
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
    function giveUp(label) {
      bubble.classList.add('expired');
      scrubber.disabled = true;
      time.textContent = label;
    }
    Q().loadAudio(audio, item.media_id, {
      onExpired: function () { giveUp('Expired'); },
      onFailed: function () { giveUp('Can\u2019t play'); },
    });
    players.add(audio);
    bubble.appendChild(play);
    bubble.appendChild(scrubber);
    bubble.appendChild(time);
    bubble.appendChild(audio);
    paint();
    return bubble;
  }

  // Whisper writes one segment per line; the transcript reads (and copies) as one paragraph.
  function flowingText(text) { return text.replace(/\s+/g, ' ').trim(); }

  function paintTranscript(slot, entry, recent) {
    slot.classList.remove('pending', 'failed', 'expanded');
    const text = entry && typeof entry.text === 'string' ? flowingText(entry.text) : '';
    const hasText = !!text;
    if (slot.mineruVoiceBubble) setVoiceActionSources(slot.mineruVoiceBubble, text);
    if (hasText) {
      slot.textContent = text;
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
    // Set the clamp class now, before observing: if the first observer callback added it, the slot
    // would resize inside its own callback (WebKit reports a ResizeObserver loop error). A slot that
    // already holds text when built (a mirrored voice note, a history row) hit exactly that.
    refreshTranscriptToggle(slot);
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
    slot.mineruSentAt = tsSeconds || 0;
    if (clientMsgId) transcriptSlots.set(clientMsgId, slot);
    repaintTranscript(slot, clientMsgId);
    const left = TRANSCRIBING_WINDOW_SECONDS - (Date.now() / 1000 - slot.mineruSentAt);
    if (left > 0 && !(clientMsgId && transcripts.has(clientMsgId))) {
      window.setTimeout(function () { repaintTranscript(slot, clientMsgId); }, left * 1000 + 50);
    }
    return slot;
  }

  // "Transcribing…" while recent and not undelivered; a transcript or a failure always shows.
  function repaintTranscript(slot, clientMsgId) {
    const recent = Date.now() / 1000 - slot.mineruSentAt < TRANSCRIBING_WINDOW_SECONDS;
    const waiting = recent && !(clientMsgId && undeliveredVoice.has(clientMsgId));
    paintTranscript(slot, clientMsgId ? transcripts.get(clientMsgId) : null, waiting);
  }

  // A notice's delivery marker (`meta.undelivered` / `meta.delivered`, the same ids chat_owner_rows uses).
  function applyDeliveryMarker(meta) {
    if (!meta || typeof meta !== 'object') return;
    let id = null;
    if (typeof meta.undelivered === 'string') { id = meta.undelivered; undeliveredVoice.add(id); }
    else if (typeof meta.delivered === 'string') { id = meta.delivered; undeliveredVoice.delete(id); }
    const slot = id ? transcriptSlots.get(id) : null;
    if (slot) repaintTranscript(slot, id);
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

  // One rounded bubble around a photo grid or video and its caption, iMessage style: the media
  // fills the bubble's width at the top and its corners clip it, the caption sits below inside.
  // Both pieces stay `.chat-bubble`s of their own, so the long-press menu still offers the right
  // actions for each (Quote "Photo: ..." on the media, Select text on the caption).
  function buildMediaCard(side, media, caption) {
    const card = el('div', 'chat-media-card ' + (side === 'owner' ? 'owner-card' : 'assistant-card'));
    card.appendChild(media);
    if (caption) {
      card.classList.add('has-caption');
      card.appendChild(caption);
    }
    return card;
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
    const caption = text && text.trim() ? buildCaption(text, 'owner') : null;
    let carded = false;
    if (kind === 'photo') {
      const grid = buildPhotoGrid(attachments.filter(function (a) { return a.kind === 'photo'; }));
      setMediaActionSources(grid, photoLabel(Number(grid.dataset.count)), text);
      row.appendChild(buildMediaCard('owner', grid, caption));
      carded = true;
    } else if (kind === 'video') {
      const video = buildVideo(attachments[0]);
      setMediaActionSources(video, 'Video', text);
      row.appendChild(buildMediaCard('owner', video, caption));
      carded = true;
    } else if (kind === 'document') row.appendChild(buildDocument(attachments[0]));
    else if (kind === 'voice') {
      const voice = buildVoice(attachments[0]);
      setVoiceActionSources(voice, '');
      const slot = buildTranscriptSlot(clientMsgId, tsSeconds, voice);
      row.appendChild(voice);
      row.appendChild(slot);
      row.appendChild(buildTranscriptToggle(slot));
    }
    if (caption && !carded) row.appendChild(caption);
    row.appendChild(R().buildMeta());
    R().attachStamp(row, tsSeconds);
    return row;
  }

  // An outbound `media` event (a delivery script's photo or video), assistant side.
  // `caption` ({text, bubble}, chat_delivery_rows.js) replaces the event's body: `text` for Copy and
  // Quote, `bubble` an already rendered caption (null: show `text` as plain text).
  function buildMediaEventRow(event, tsSeconds, caption) {
    const meta = event.meta || {};
    const row = el('div', 'chat-row assistant has-media');
    const item = normalizeAttachments([{ media_id: meta.media_id, kind: meta.kind, width: meta.width, height: meta.height,
      size: meta.size }])[0];
    const captionText = caption ? caption.text : event.body;
    let captionBubble = null;
    if (caption && caption.bubble) {
      captionBubble = caption.bubble;
      captionBubble.classList.add('chat-caption');
      captionBubble.mineruCopySource = captionText;
    } else if (typeof captionText === 'string' && captionText.trim()) {
      captionBubble = buildCaption(captionText, 'assistant');
    }
    if (!item || (item.kind !== 'photo' && item.kind !== 'video')) {
      row.appendChild(buildExpired('Attachment unavailable'));
      if (captionBubble) row.appendChild(captionBubble);
    } else {
      const media = item.kind === 'photo' ? buildPhotoGrid([item]) : buildVideo(item);
      setMediaActionSources(media, item.kind === 'photo' ? 'Photo' : 'Video', captionText);
      row.appendChild(buildMediaCard('assistant', media, captionBubble));
    }
    row.appendChild(R().buildMeta());
    R().attachStamp(row, tsSeconds);
    return row;
  }

  window.MineruChatMediaRender = {
    buildOwnerMediaRow, buildMediaEventRow, applyTranscript, applyDeliveryMarker, normalizeAttachments, mediaUrl,
    // [origin hook] chat_origin_rows.js builds mirrored rows from these pieces.
    buildPhotoGrid, buildDocument, buildTranscriptToggle, setMediaActionSources, buildMediaCard,
  };
})();
