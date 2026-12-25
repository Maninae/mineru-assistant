/*
 * Chat attachments, the byte side: photo downscale and the streamed upload POST.
 *
 * Stateless helpers; chat_media_tray.js owns which chip is in which state.
 *
 * - preparePhoto(file): decode (createImageBitmap with EXIF orientation, else an
 *   <img> on a blob URL), scale so the long edge is at most PHOTO_MAX_EDGE_PX, and
 *   re-encode as JPEG q 0.85 (this also drops EXIF, GPS included). When the browser
 *   cannot decode the file (HEIC outside Safari), the ORIGINAL bytes are returned
 *   with `converted: false`: the server converts HEIC itself.
 * - upload(kind, blob, options): POST /api/chat/upload as application/octet-stream
 *   over XHR (fetch has no upload progress). Resolves {status, data, retryAfterMs};
 *   status 0 is a network failure or an abort. Never rejects.
 */
(function () {
  'use strict';

  const PHOTO_MAX_EDGE_PX = 2560;
  const PHOTO_JPEG_QUALITY = 0.85;
  const UPLOAD_TIMEOUT_MS = 620 * 1000;   // the server's overall deadline is 600 s

  function decodeWithImageElement(file) {
    return new Promise(function (resolve, reject) {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = function () { resolve({ source: img, width: img.naturalWidth, height: img.naturalHeight, url: url }); };
      img.onerror = function () { URL.revokeObjectURL(url); reject(new Error('undecodable')); };
      img.src = url;
    });
  }

  async function decodeImage(file) {
    if (typeof createImageBitmap === 'function') {
      try {
        const bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' });
        return { source: bitmap, width: bitmap.width, height: bitmap.height, url: null };
      } catch (_) { /* fall through to <img> */ }
    }
    return decodeWithImageElement(file);
  }

  function canvasToJpeg(canvas) {
    return new Promise(function (resolve) {
      canvas.toBlob(function (blob) { resolve(blob); }, 'image/jpeg', PHOTO_JPEG_QUALITY);
    });
  }

  // Returns {blob, width, height, converted}. Never rejects.
  async function preparePhoto(file) {
    let decoded = null;
    try {
      decoded = await decodeImage(file);
      if (!decoded.width || !decoded.height) throw new Error('empty image');
      const scale = Math.min(1, PHOTO_MAX_EDGE_PX / Math.max(decoded.width, decoded.height));
      const width = Math.max(1, Math.round(decoded.width * scale));
      const height = Math.max(1, Math.round(decoded.height * scale));
      const canvas = document.createElement('canvas');
      canvas.width = width;
      canvas.height = height;
      canvas.getContext('2d').drawImage(decoded.source, 0, 0, width, height);
      const blob = await canvasToJpeg(canvas);
      canvas.width = 0;   // free the backing store now (iOS keeps a tight canvas memory budget)
      canvas.height = 0;
      if (!blob) throw new Error('encode failed');
      return { blob: blob, width: width, height: height, converted: true };
    } catch (_) {
      return { blob: file, width: null, height: null, converted: false };
    } finally {
      if (decoded && decoded.source && typeof decoded.source.close === 'function') decoded.source.close();
      if (decoded && decoded.url) URL.revokeObjectURL(decoded.url);
    }
  }

  function parseJson(text) {
    try { return JSON.parse(text); } catch (_) { return null; }
  }

  // options: {name?, duration?, onProgress?(fraction)}. Returns {promise, abort}.
  function upload(kind, blob, options) {
    const opts = options || {};
    const params = new URLSearchParams({ kind: kind });
    if (opts.name) params.set('name', opts.name);
    if (typeof opts.duration === 'number' && isFinite(opts.duration)) params.set('duration', opts.duration.toFixed(2));
    const xhr = new XMLHttpRequest();
    const promise = new Promise(function (resolve) {
      xhr.open('POST', '/api/chat/upload?' + params.toString());
      xhr.setRequestHeader('Content-Type', 'application/octet-stream');
      xhr.timeout = UPLOAD_TIMEOUT_MS;
      xhr.upload.onprogress = function (event) {
        if (event.lengthComputable && opts.onProgress) opts.onProgress(event.loaded / event.total);
      };
      xhr.onload = function () {
        const retryAfter = Number(xhr.getResponseHeader('Retry-After')) || 0;
        resolve({ status: xhr.status, data: parseJson(xhr.responseText), retryAfterMs: retryAfter * 1000 });
      };
      xhr.onerror = xhr.ontimeout = xhr.onabort = function () { resolve({ status: 0, data: null, retryAfterMs: 0 }); };
      xhr.send(blob);
    });
    return { promise: promise, abort: function () { xhr.abort(); } };
  }

  window.MineruChatMediaUpload = { preparePhoto, upload, PHOTO_MAX_EDGE_PX };
})();
