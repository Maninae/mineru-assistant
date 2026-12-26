/*
 * Attachment tray above the composer: one chip per attachment, its upload, its state.
 *
 * Chip states: preparing (photo decode) -> queued -> uploading -> done, or
 *   failed   (network, 5xx, 507, 429/503 after their Retry-After retries): "Retry"
 *   rejected (400 / 413 / too big / wrong type): shows the reason, cannot be retried
 *   locked   (423): waits; rearm() after an unlock uploads it again.
 *
 * - At most UPLOAD_CONCURRENCY uploads run at once (the server refuses a third).
 * - Photos: at most MAX_PHOTOS in the tray (extra ones dropped with a hint).
 * - Bytes: at most TRAY_MAX_UNSENT_BYTES of chips waiting (below the server's 1 GiB
 *   pending budget, whose reclaim would otherwise take an early chip of a tray still being
 *   filled); a file past it is refused with "Send these first".
 * - Each chip's Retry and Remove buttons are labelled with its position and name.
 * - takeGroups(): what one Send turns into: every photo as ONE album
 *   message, then every other chip as its own message, in tray order. The tray is
 *   emptied; each chip's blob preview is handed to chat_media_queue.js (handOff), which
 *   lets the optimistic row show it and revokes it once nothing shows it. A chip holds
 *   its preview (holdLocal) and releases it when removed (releaseLocal); never revoke here.
 * - A voice chip carries autoSend: once uploaded it leaves the tray and is sent alone.
 * - Untrusted file names reach the DOM via textContent only.
 *
 * deps: {trayEl, showHint(text, tone), onChange(), onLocked(hint), onFatal(kind), onAutoSend(records)}
 */
(function () {
  'use strict';

  const U = () => window.MineruChatMediaUpload;
  const Q = () => window.MineruChatMediaQueue;
  const UPLOAD_CONCURRENCY = 2;
  const MAX_PHOTOS = 10;
  const MAX_CHIPS = 20;
  const MAX_BUSY_RETRIES = 3;
  const MIB = 1024 * 1024;
  // Below the server's PENDING_BUDGET_BYTES (1 GiB, lib/chat_media_sweep.py), with headroom for another tab.
  const TRAY_MAX_UNSENT_BYTES = 900 * MIB;
  // Input caps per kind (the server's, app/CLAUDE.md contract #20); checked here only to fail fast.
  const KIND_CAP_BYTES = { photo: 25 * MIB, video: 100 * MIB, document: 20 * MIB, voice: 10 * MIB };
  const DOCUMENT_EXTENSIONS = ['.pdf', '.txt', '.md', '.csv', '.json', '.log', '.tsv', '.yaml', '.yml'];
  const PHOTO_EXTENSIONS = ['.jpg', '.jpeg', '.png', '.gif', '.webp', '.heic', '.heif'];
  const VIDEO_EXTENSIONS = ['.mp4', '.mov', '.m4v'];
  const RING_RADIUS = 15;
  const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const KIND_ICON = { document: '📄', video: '🎬', voice: '🎙️', photo: '🖼️' };

  function extensionOf(name) {
    const match = /\.[A-Za-z0-9]+$/.exec(name || '');
    return match ? match[0].toLowerCase() : '';
  }

  // Kind from the browser's type, else the extension (Chromium reports HEIC as '').
  function kindForFile(file) {
    const type = (file.type || '').toLowerCase();
    const ext = extensionOf(file.name);
    if (type.indexOf('image/') === 0 || PHOTO_EXTENSIONS.indexOf(ext) !== -1) {
      return type === 'image/svg+xml' ? null : 'photo';
    }
    if (type.indexOf('video/') === 0 || VIDEO_EXTENSIONS.indexOf(ext) !== -1) return 'video';
    if (DOCUMENT_EXTENSIONS.indexOf(ext) !== -1) return 'document';
    return null;
  }

  function formatSize(bytes) {
    if (typeof bytes !== 'number' || !isFinite(bytes) || bytes < 0) return '';   // null / missing size: no size
    if (bytes < 1024) return bytes + ' B';
    if (bytes < MIB) return Math.round(bytes / 1024) + ' KB';
    return (bytes / MIB).toFixed(bytes < 10 * MIB ? 1 : 0) + ' MB';
  }

  function formatDuration(seconds) {
    const total = Math.max(0, Math.round(seconds || 0));
    return Math.floor(total / 60) + ':' + String(total % 60).padStart(2, '0');
  }

  // The upload route's machine reasons (lib/chat_media_*.py), each as a phrase that fits the chip.
  const REJECTION_TEXT = {
    too_large: 'Too large to send',
    empty: 'The file is empty',
    too_long: 'Longer than 3 minutes',
    voice_no_audio: 'Not a playable recording',
    voice_has_video: 'Not a playable recording',
    not_mp4_audio: 'Not a playable recording',
    no_duration: 'Not a playable recording',
    not_an_image: 'Couldn\u2019t read this photo',
    convert_failed: 'Couldn\u2019t read this photo',
    not_a_video: 'Not a playable video',
    bad_name: 'File name not allowed',
    document_type: 'File type not supported',
    unknown_media: 'File type not supported',
    bad_kind: 'File type not supported',
    not_pdf: 'Not a real PDF',
    nul_byte: 'Not a plain text file',
    not_utf8: 'Not a plain text file',
  };

  // Returns the chip line; an unknown reason gets the generic line (the raw reason goes in the chip's title).
  function describeRejection(status, data) {
    if (status === 413) return 'Too large to send';
    if (status === 415) return 'File type not supported';
    const reason = data && typeof data.reason === 'string' ? data.reason : '';
    return Object.prototype.hasOwnProperty.call(REJECTION_TEXT, reason) ? REJECTION_TEXT[reason] : 'Can\u2019t send this file';
  }

  function create(deps) {
    const items = [];
    let nextKey = 1;

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text != null) node.textContent = text;
      return node;
    }

    function photoCount() { return items.filter(function (item) { return item.kind === 'photo'; }).length; }

    // Bytes the tray's chips will hold on the server as unsent uploads (rejected chips hold none).
    function unsentBytes() {
      return items.reduce(function (total, item) { return item.state === 'rejected' ? total : total + (item.size || 0); }, 0);
    }

    // ---- rendering ---------------------------------------------------------

    function buildRing() {
      const svg = document.createElementNS(SVG_NS, 'svg');
      svg.setAttribute('class', 'chat-chip-ring');
      svg.setAttribute('viewBox', '0 0 36 36');
      svg.setAttribute('aria-hidden', 'true');
      ['track', 'bar'].forEach(function (part) {
        const circle = document.createElementNS(SVG_NS, 'circle');
        circle.setAttribute('class', 'chat-chip-ring-' + part);
        circle.setAttribute('cx', '18');
        circle.setAttribute('cy', '18');
        circle.setAttribute('r', String(RING_RADIUS));
        if (part === 'bar') circle.style.strokeDasharray = RING_CIRCUMFERENCE.toFixed(2);
        svg.appendChild(circle);
      });
      return svg;
    }

    function buildChip(item) {
      const chip = el('div', 'chat-chip chat-chip-' + item.kind);
      const thumb = el('div', 'chat-chip-thumb');
      if (item.previewUrl && item.kind === 'photo') {
        const img = el('img');
        img.alt = '';
        img.src = item.previewUrl;
        thumb.appendChild(img);
      } else {
        thumb.appendChild(el('span', 'chat-chip-icon', KIND_ICON[item.kind]));
      }
      thumb.appendChild(buildRing());
      chip.appendChild(thumb);
      const text = el('div', 'chat-chip-text');
      text.appendChild(el('span', 'chat-chip-name'));
      text.appendChild(el('span', 'chat-chip-sub'));
      chip.appendChild(text);
      const retry = el('button', 'chat-chip-retry', 'Retry');
      retry.type = 'button';
      item.retryButton = retry;
      retry.addEventListener('click', function () { retryItem(item); });
      chip.appendChild(retry);
      const remove = el('button', 'chat-chip-remove');
      remove.type = 'button';
      item.removeButton = remove;
      remove.appendChild(el('span', null, '\u00d7'));
      remove.addEventListener('click', function () { removeItem(item); });
      chip.appendChild(remove);
      // Keep the keyboard where it is: tapping a chip control must not blur the composer.
      [retry, remove].forEach(function (button) {
        button.addEventListener('pointerdown', function (event) { event.preventDefault(); });
      });
      item.chip = chip;
      paintChip(item);
      return chip;
    }

    function chipLabel(item) {
      if (item.kind === 'voice') return 'Voice message';
      if (item.kind === 'photo') return item.name || 'Photo';
      return item.name || (item.kind === 'video' ? 'Video' : 'File');
    }

    function chipSub(item) {
      switch (item.state) {
        case 'preparing': return 'Preparing\u2026';
        case 'queued':
        case 'waiting': return 'Waiting\u2026';
        case 'uploading': return 'Uploading ' + Math.round(item.progress * 100) + '%';
        case 'failed': return item.reason || 'Upload failed';
        case 'rejected': return item.reason || 'Can\u2019t send this file';
        case 'locked': return 'Waiting for unlock';
        default:
          return item.kind === 'voice' ? formatDuration(item.duration) : formatSize(item.size);
      }
    }

    function paintChip(item) {
      const chip = item.chip;
      if (!chip) return;
      chip.dataset.state = item.state;
      chip.querySelector('.chat-chip-name').textContent = chipLabel(item);
      chip.querySelector('.chat-chip-sub').textContent = chipSub(item);
      chip.querySelector('.chat-chip-retry').hidden = item.state !== 'failed';
      const busy = ['uploading', 'queued', 'waiting', 'preparing'].indexOf(item.state) !== -1;
      chip.classList.toggle('busy', busy);
      const bar = chip.querySelector('.chat-chip-ring-bar');
      const fraction = item.state === 'uploading' ? Math.max(0.04, item.progress) : 0;
      bar.style.strokeDashoffset = (RING_CIRCUMFERENCE * (1 - fraction)).toFixed(2);
    }

    // "Remove attachment 2 of 3, IMG_0042.jpg": a screen reader can tell the chips apart.
    function labelButtons() {
      items.forEach(function (item, index) {
        if (!item.removeButton) return;
        const which = 'attachment ' + (index + 1) + ' of ' + items.length + ', ' + chipLabel(item);
        item.removeButton.setAttribute('aria-label', 'Remove ' + which);
        item.retryButton.setAttribute('aria-label', 'Retry ' + which);
      });
    }

    function render() {
      deps.trayEl.hidden = items.length === 0;
      labelButtons();
      deps.onChange();
    }

    function setState(item, state, extra) {
      item.state = state;
      Object.assign(item, extra || {});
      paintChip(item);
      render();
    }

    // ---- upload queue ------------------------------------------------------

    function activeUploads() {
      return items.filter(function (item) { return item.state === 'uploading'; }).length;
    }

    function pump() {
      for (let index = 0; index < items.length && activeUploads() < UPLOAD_CONCURRENCY; index += 1) {
        if (items[index].state === 'queued') startUpload(items[index]);
      }
    }

    async function startUpload(item) {
      setState(item, 'uploading', { progress: 0, reason: '' });
      const request = U().upload(item.kind, item.blob, {
        name: item.kind === 'document' ? item.name : null,
        duration: item.kind === 'voice' ? item.duration : null,
        onProgress: function (fraction) {
          if (item.state !== 'uploading') return;
          item.progress = fraction;
          paintChip(item);
        },
      });
      item.abort = request.abort;
      const result = await request.promise;
      item.abort = null;
      if (item.removed) return;
      handleResult(item, result);
      pump();
    }

    function handleResult(item, result) {
      const status = result.status;
      if (status === 200 && result.data && typeof result.data.media_id === 'string') {
        setState(item, 'done', { record: recordFor(item, result.data) });
        if (item.autoSend) {
          if (item.previewUrl) Q().handOff(item.previewUrl);
          detach(item);
          deps.onAutoSend([item.record]);
        }
        return;
      }
      if (status === 423) {
        setState(item, 'locked');
        deps.onLocked('Locked. Unlock, then the attachment uploads again.');
        return;
      }
      if (status === 401 || status === 404) {
        setState(item, 'failed', { reason: 'Upload failed' });
        deps.onFatal(status === 401 ? 'locked' : 'unavailable');
        return;
      }
      if ((status === 429 || status === 503) && item.busyRetries < MAX_BUSY_RETRIES) {
        // Busy or rate limited: wait out Retry-After, then queue again (shown as "Waiting…").
        item.busyRetries += 1;
        setState(item, 'waiting');
        window.setTimeout(function () {
          if (item.removed || item.state !== 'waiting') return;
          setState(item, 'queued');
          pump();
        }, Math.max(result.retryAfterMs, 1000));
        return;
      }
      if (status === 400 || status === 413 || status === 415) {
        const raw = result.data && typeof result.data.reason === 'string' ? result.data.reason.slice(0, 40) : '';
        if (item.chip && raw) item.chip.title = raw;   // the machine reason, for a long-press / hover
        setState(item, 'rejected', { reason: describeRejection(status, result.data) });
        return;
      }
      const reason = status === 507 ? storageReason(result.data) : (status === 0 ? 'No connection' : 'Upload failed');
      setState(item, 'failed', { reason: reason });
    }

    // A 507's cause: unsent uploads past their ceiling (frees as old chips age out) or a full store.
    function storageReason(data) {
      return data && data.error === 'too many unsent uploads' ? 'Too many unsent attachments' : 'Server is out of space';
    }

    // The attachment as the send route and the renderers want it.
    function recordFor(item, data) {
      const numberOrNull = function (value) { return typeof value === 'number' && isFinite(value) ? value : null; };
      return {
        media_id: data.media_id,
        kind: item.kind,
        mime: typeof data.mime === 'string' ? data.mime : '',
        size: numberOrNull(data.size) || item.size,
        width: numberOrNull(data.width) || item.width || null,
        height: numberOrNull(data.height) || item.height || null,
        duration_s: numberOrNull(data.duration_s) || (item.kind === 'voice' ? item.duration : null),
        name: typeof data.name === 'string' ? data.name : (item.kind === 'document' ? item.name : null),
        previewUrl: registerPreview(data.media_id, item.previewUrl),
      };
    }

    // The renderers find this page's preview by media id through the queue, never through event data.
    function registerPreview(mediaId, url) {
      if (url) Q().registerLocalPreview(mediaId, url);
      return url || null;
    }

    function setPreview(item, url) {
      item.previewUrl = url;
      Q().holdLocal(url);
      return url;
    }

    function retryItem(item) {
      if (item.state !== 'failed' && item.state !== 'locked') return;
      item.busyRetries = 0;
      setState(item, 'queued');
      pump();
    }

    // ---- adding and removing ----------------------------------------------

    function addItem(item) {
      item.key = nextKey;
      nextKey += 1;
      item.busyRetries = 0;
      item.progress = 0;
      items.push(item);
      deps.trayEl.appendChild(buildChip(item));
      render();
      return item;
    }

    function detach(item) {
      const index = items.indexOf(item);
      if (index !== -1) items.splice(index, 1);
      if (item.chip) item.chip.remove();
      item.chip = null;
      item.removeButton = item.retryButton = null;
      render();
    }

    function removeItem(item) {
      item.removed = true;
      if (item.abort) item.abort();
      if (item.previewUrl) Q().releaseLocal(item.previewUrl);
      detach(item);
      pump();
    }

    async function addPhoto(file) {
      const item = addItem({ kind: 'photo', name: file.name || null, size: file.size, state: 'preparing' });
      const prepared = await U().preparePhoto(file);
      if (item.removed) return;
      item.blob = prepared.blob;
      item.size = prepared.blob.size;
      item.width = prepared.width;
      item.height = prepared.height;
      if (prepared.converted) {
        setPreview(item, URL.createObjectURL(prepared.blob));
        const thumb = item.chip.querySelector('.chat-chip-thumb');
        thumb.replaceChild(Object.assign(document.createElement('img'), { alt: '', src: item.previewUrl }),
          thumb.firstChild);
      }
      if (item.size > KIND_CAP_BYTES.photo) { setState(item, 'rejected', { reason: 'Too large to send' }); return; }
      setState(item, 'queued');
      pump();
    }

    function addOther(file, kind) {
      const item = addItem({ kind: kind, name: file.name || null, size: file.size, blob: file, state: 'queued' });
      if (kind === 'video') setPreview(item, URL.createObjectURL(file));
      if (file.size > KIND_CAP_BYTES[kind]) { setState(item, 'rejected', { reason: 'Too large to send' }); return; }
      pump();
    }

    // files: a FileList or array. Photos beyond MAX_PHOTOS are dropped with a hint.
    function addFiles(files) {
      let droppedPhotos = 0;
      let unsupported = 0;
      let overBytes = 0;
      Array.prototype.forEach.call(files || [], function (file) {
        const kind = kindForFile(file);
        if (!kind) { unsupported += 1; return; }
        if (items.length >= MAX_CHIPS) { unsupported += 1; return; }
        if (file.size <= KIND_CAP_BYTES[kind] && unsentBytes() + file.size > TRAY_MAX_UNSENT_BYTES) {
          overBytes += 1;
          return;
        }
        if (kind === 'photo') {
          if (photoCount() >= MAX_PHOTOS) { droppedPhotos += 1; return; }
          addPhoto(file);
        } else {
          addOther(file, kind);
        }
      });
      if (overBytes) deps.showHint('Send these first: the tray holds up to ' + Math.round(TRAY_MAX_UNSENT_BYTES / MIB)
        + ' MB at a time.', 'error');
      else if (droppedPhotos) deps.showHint('Up to ' + MAX_PHOTOS + ' photos per message: kept the first ' + MAX_PHOTOS + '.');
      else if (unsupported) deps.showHint('Some files can\u2019t be sent here (photos, videos, PDF and text files only).', 'error');
    }

    // options.autoSend (default true): send on its own once uploaded.
    function addVoice(blob, durationSeconds, options) {
      const autoSend = !options || options.autoSend !== false;
      const item = addItem({ kind: 'voice', name: null, size: blob.size, blob: blob, duration: durationSeconds,
        state: 'queued', autoSend: autoSend });
      setPreview(item, URL.createObjectURL(blob));
      if (blob.size > KIND_CAP_BYTES.voice) { setState(item, 'rejected', { reason: 'Too large to send' }); return; }
      pump();
    }

    // ---- send side ---------------------------------------------------------

    function count() { return items.length; }
    function ready() {
      return items.length > 0 && items.every(function (item) { return item.state === 'done'; });
    }

    function takeGroups() {
      if (!ready()) return [];
      const photos = items.filter(function (item) { return item.kind === 'photo'; }).map(function (item) { return item.record; });
      const others = items.filter(function (item) { return item.kind !== 'photo'; }).map(function (item) { return [item.record]; });
      items.slice().forEach(function (item) {
        if (item.previewUrl) Q().handOff(item.previewUrl);
        detach(item);
      });
      return (photos.length ? [photos] : []).concat(others);
    }

    // A send refused with 423 before it reached the log: its uploads (still pending server-side) come back.
    function restore(records) {
      (records || []).forEach(function (record) {
        if (items.some(function (item) { return item.record && item.record.media_id === record.media_id; })) return;
        if (record.previewUrl) Q().holdLocal(record.previewUrl);   // before the row that showed it is swept
        addItem({ kind: record.kind, name: record.name, size: record.size, width: record.width, height: record.height,
          duration: record.duration_s, previewUrl: record.previewUrl, record: record, state: 'done' });
      });
    }

    function rearm() {
      items.forEach(function (item) { if (item.state === 'locked') { item.state = 'queued'; paintChip(item); } });
      pump();
    }

    function clear() { items.slice().forEach(removeItem); }

    return { addFiles, addVoice, count, ready, takeGroups, restore, rearm, clear };
  }

  window.MineruChatMediaTray = { create, formatSize, formatDuration, kindForFile };
})();
