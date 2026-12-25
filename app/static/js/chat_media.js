/*
 * Chat attachments coordinator: wires the 📎 sheet, paste, the tray and the voice
 * recorder into the composer. chat.js creates it once and talks only to this.
 *
 *   chat_media_upload.js  photo downscale + the streamed upload POST
 *   chat_media_tray.js    chips, their uploads and states, what one Send becomes
 *   chat_voice.js         mic button, recording bar, mic-permission sheet
 *   chat_media_render.js  attachments in the transcript (+ voice player, transcripts)
 *   chat_media_viewer.js  full-screen photo viewer
 *
 * - File inputs are created per use from the owner's tap and removed afterwards
 *   (a lingering input could be re-triggered by anything that can click it).
 * - Paste: image files on the clipboard become photo chips; the default paste is
 *   prevented only when there are files, so pasting text is untouched.
 * - While locked the 📎 and mic hide (an upload would be refused); the tray stays.
 *
 * nodes: {form, input, attachButton, tray, mic, voiceBar, voiceTimer, voiceCancel, sheetHost}
 * deps:  {refreshComposer(), showHint(text, tone), onLocked(hint), onFatal(kind), sendGroups(groups)}
 */
(function () {
  'use strict';

  const PHOTO_VIDEO_ACCEPT = 'image/*,video/*';
  const FILE_ACCEPT = '.pdf,.txt,.md,.csv,.json,.log,.tsv,.yaml,.yml,application/pdf,text/*';

  function attach(nodes, deps) {
    let locked = true;   // until chat.js reports the first lock state
    let sheet = null;
    let pendingInput = null;

    const tray = window.MineruChatMediaTray.create({
      trayEl: nodes.tray,
      showHint: deps.showHint,
      onChange: refresh,
      onLocked: deps.onLocked,
      onFatal: deps.onFatal,
      onAutoSend: function (records) { deps.sendGroups([records]); },
    });

    let voice = null;
    voice = window.MineruChatVoice.attach({
      form: nodes.form, micButton: nodes.mic, bar: nodes.voiceBar, timerEl: nodes.voiceTimer,
      cancelButton: nodes.voiceCancel, sheetHost: nodes.sheetHost,
      canOffer: function () {
        return !locked && !nodes.input.hidden && !nodes.input.value.trim() && tray.count() === 0;
      },
      onRecorded: function (blob, seconds, options) { tray.addVoice(blob, seconds, options); },
      showHint: deps.showHint,
      onStateChange: deps.refreshComposer,
    });

    function refresh() {
      nodes.attachButton.hidden = locked;
      if (voice) voice.refresh();
      deps.refreshComposer();
    }

    // ---- the 📎 sheet --------------------------------------------------------

    function closeSheet() {
      if (sheet) sheet.remove();
      sheet = null;
      nodes.attachButton.setAttribute('aria-expanded', 'false');
    }

    function pickFiles(accept, multiple) {
      closeSheet();
      if (pendingInput) pendingInput.remove();
      const input = document.createElement('input');
      input.type = 'file';
      input.accept = accept;
      input.multiple = multiple;
      input.className = 'chat-file-input';
      input.tabIndex = -1;
      input.setAttribute('aria-hidden', 'true');
      const done = function () {
        if (input.files && input.files.length) tray.addFiles(Array.from(input.files));
        input.remove();
        if (pendingInput === input) pendingInput = null;
      };
      input.addEventListener('change', done);
      input.addEventListener('cancel', done);
      document.body.appendChild(input);
      pendingInput = input;
      input.click();   // still inside the owner's tap, so the picker is allowed to open
    }

    function openSheet() {
      closeSheet();
      sheet = document.createElement('div');
      sheet.className = 'chat-attach-sheet';
      sheet.setAttribute('role', 'menu');
      [
        { label: 'Photos & videos', icon: '🖼️', accept: PHOTO_VIDEO_ACCEPT },
        { label: 'File', icon: '📄', accept: FILE_ACCEPT },
      ].forEach(function (option) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'chat-attach-option';
        button.setAttribute('role', 'menuitem');
        const icon = document.createElement('span');
        icon.className = 'chat-attach-option-icon';
        icon.setAttribute('aria-hidden', 'true');
        icon.textContent = option.icon;
        button.appendChild(icon);
        button.appendChild(document.createTextNode(option.label));
        button.addEventListener('pointerdown', function (event) { event.preventDefault(); });
        button.addEventListener('click', function () { pickFiles(option.accept, true); });
        sheet.appendChild(button);
      });
      nodes.form.appendChild(sheet);
      nodes.attachButton.setAttribute('aria-expanded', 'true');
    }

    nodes.attachButton.addEventListener('pointerdown', function (event) { event.preventDefault(); });
    nodes.attachButton.addEventListener('click', function () {
      if (sheet) closeSheet(); else openSheet();
    });
    document.addEventListener('pointerdown', function (event) {
      if (sheet && !sheet.contains(event.target) && event.target !== nodes.attachButton
        && !nodes.attachButton.contains(event.target)) closeSheet();
    }, true);
    document.addEventListener('keydown', function (event) { if (event.key === 'Escape') closeSheet(); });

    // ---- paste and typing ---------------------------------------------------

    nodes.input.addEventListener('paste', function (event) {
      const data = event.clipboardData;
      if (!data || locked) return;
      const files = [];
      Array.prototype.forEach.call(data.items || [], function (item) {
        if (item.kind !== 'file' || !/^image\//.test(item.type)) return;
        const file = item.getAsFile();
        if (file) files.push(file);
      });
      if (!files.length) return;
      event.preventDefault();
      tray.addFiles(files);
    });
    nodes.input.addEventListener('input', function () { voice.refresh(); });

    refresh();
    return {
      attachments: { count: tray.count, ready: tray.ready },
      takeGroups: tray.takeGroups,
      restore: function (records) { tray.restore(records); },
      setLocked: function (isLocked) {
        locked = isLocked;
        if (locked) closeSheet();
        refresh();
      },
      rearm: tray.rearm,
      refresh: refresh,
      leave: function () { closeSheet(); voice.leave(); },
    };
  }

  window.MineruChatMedia = { attach };
})();
