// Runs the shipped chat_voice.js, chat_media_tray.js and chat_media_render.js under node on a stub DOM.
// Usage: node chat_media_dom_harness.js <static_js_dir> <scenario>; prints one JSON line.
// No real microphone: getUserMedia and MediaRecorder are fakes whose answers the scenario controls.
'use strict';
const path = require('path');
const { installDom } = require('./dom_stub');
const [staticJs, scenario] = process.argv.slice(2);
const dom = installDom();
const MIB = 1024 * 1024;

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const id = (n) => n.toString(16).padStart(24, '0');

// ---- fake microphone ----------------------------------------------------------

const streams = [];
function fakeStream() {
  const track = { live: true, stop() { this.live = false; } };
  const stream = { getTracks: () => [track], track };
  streams.push(stream);
  return stream;
}
const liveTracks = () => streams.filter((stream) => stream.track.live).length;

const micRequests = [];   // one deferred per getUserMedia call
function installMicrophone() {
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { mediaDevices: {
    getUserMedia() {
      return new Promise((resolve, reject) => micRequests.push({ resolve, reject }));
    },
  } } });
  global.MediaRecorder = class {
    static isTypeSupported() { return true; }
    constructor(stream) { this.stream = stream; }
    start() { this.state = 'recording'; }
    stop() {
      setTimeout(() => { this.ondataavailable({ data: { size: 10 } }); this.onstop(); }, 0);
    }
  };
}

let clockMs = 1000;   // performance.now() of the fake clock (0 would read as "not started")
function installClock() { performance.now = () => clockMs; }

function attachVoice() {
  window.MineruChatMediaTray = { formatDuration: (seconds) => String(seconds) };
  require(path.join(staticJs, 'chat_voice.js'));
  const make = (tag) => { const node = document.createElement(tag); document.body.appendChild(node); return node; };
  const recorded = [];
  const hints = [];
  const nodes = { form: make('form'), micButton: make('button'), bar: make('div'), timerEl: make('span'),
    cancelButton: make('button'), sheetHost: make('div') };
  const api = window.MineruChatVoice.attach(Object.assign({}, nodes, {
    canOffer: () => true,
    onRecorded: (blob, seconds, options) => recorded.push({ seconds, options }),
    showHint: (text) => hints.push(text),
    onStateChange() {},
  }));
  return { api, nodes, recorded, hints };
}

const settle = () => pause(20);

// Cancel while the permission prompt is up, tap again, then both prompts answer.
async function voiceCancelRace() {
  installMicrophone();
  installClock();
  const voice = attachVoice();
  voice.nodes.micButton.click();          // start 1: asking
  voice.api.leave();                      // cancel while asking
  voice.nodes.micButton.click();          // start 2: asking
  micRequests[0].resolve(fakeStream());   // the stale answer arrives first
  await settle();
  micRequests[1].resolve(fakeStream());
  await settle();
  const recordingAfterAnswers = voice.api.isRecording();
  clockMs = 4000;
  voice.nodes.micButton.click();          // stop and send
  await settle();
  voice.nodes.micButton.click();          // start 3: asking
  voice.api.leave();
  micRequests[2].reject(Object.assign(new Error('denied'), { name: 'NotAllowedError' }));
  await settle();
  return { liveTracks: liveTracks(), streams: streams.length, recordingAfterAnswers,
    recorded: voice.recorded.length, sheetsAfterCancelledRefusal: voice.nodes.sheetHost.children.length };
}

async function startRecording(voice) {
  voice.nodes.micButton.click();
  micRequests[micRequests.length - 1].resolve(fakeStream());
  await settle();
}

// The timer tick reaches the cap: the recording stops at MAX_RECORDING_SECONDS.
async function voiceAutoStop() {
  installMicrophone();
  installClock();
  const voice = attachVoice();
  await startRecording(voice);
  clockMs = 1000 + 177.9 * 1000;
  await pause(300);
  const stillRecordingAt1779 = voice.api.isRecording();
  clockMs = 1000 + 178.05 * 1000;
  await pause(300);
  await settle();
  return { max: window.MineruChatVoice.MAX_RECORDING_SECONDS, stillRecordingAt1779,
    stoppedBy1780: !voice.api.isRecording(), recorded: voice.recorded, liveTracks: liveTracks() };
}

// No timer tick runs at all (a throttled page): the timeout armed at start still stops it.
async function voiceLateTick() {
  installMicrophone();
  installClock();
  const longTimeouts = [];
  const realSetTimeout = global.setTimeout;
  global.setInterval = () => 1;
  global.clearInterval = () => {};
  global.setTimeout = function (fn, ms, ...rest) {
    if (ms > 10000) { longTimeouts.push({ fn, ms }); return -1; }
    return realSetTimeout(fn, ms, ...rest);
  };
  const voice = attachVoice();
  await startRecording(voice);
  clockMs = 1000 + 181 * 1000;   // the page was asleep past the cap
  longTimeouts.forEach((timer) => timer.fn());
  await settle();
  return { armedMs: longTimeouts.map((timer) => timer.ms), stopped: !voice.api.isRecording(), recorded: voice.recorded };
}

async function voiceEscape() {
  installMicrophone();
  installClock();
  const voice = attachVoice();
  voice.nodes.micButton.click();
  micRequests[0].reject(Object.assign(new Error('denied'), { name: 'NotAllowedError' }));
  await settle();
  const sheetsOpen = voice.nodes.sheetHost.children.length;
  dom.dispatchDocument('keydown', { key: 'Escape' });
  return { sheetsOpen, sheetsAfterEscape: voice.nodes.sheetHost.children.length };
}

// ---- tray -------------------------------------------------------------------------

function attachTray() {
  global.URL.createObjectURL = () => 'blob:test/1';
  window.MineruChatMediaQueue = { holdLocal() {}, releaseLocal() {}, handOff() {}, registerLocalPreview() {} };
  window.MineruChatMediaUpload = { upload: () => ({ promise: new Promise(() => {}), abort() {} }) };
  require(path.join(staticJs, 'chat_media_tray.js'));
  const trayEl = document.createElement('div');
  document.body.appendChild(trayEl);
  const hints = [];
  const tray = window.MineruChatMediaTray.create({ trayEl, showHint: (text) => hints.push(text), onChange() {},
    onLocked() {}, onFatal() {}, onAutoSend() {} });
  return { tray, trayEl, hints };
}

async function trayByteCap() {
  const { tray, trayEl, hints } = attachTray();
  const videos = [];
  for (let n = 1; n <= 13; n += 1) videos.push({ name: 'clip' + n + '.mp4', type: 'video/mp4', size: 80 * MIB });
  tray.addFiles(videos);
  const chips = trayEl.children;
  return {
    chips: tray.count(),
    hints,
    removeLabel: chips[1].querySelector('.chat-chip-remove').getAttribute('aria-label'),
    retryLabel: chips[1].querySelector('.chat-chip-retry').getAttribute('aria-label'),
  };
}

// ---- transcript slot ------------------------------------------------------------------

function attachRender() {
  window.MineruChatMediaTray = { formatDuration: (seconds) => String(seconds), formatSize: String };
  window.MineruChatMediaQueue = { loadAudio() {}, loadPhoto() {}, loadVideo() {} };
  window.MineruChatRender = {
    el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text != null) node.textContent = text;
      return node;
    },
    buildMeta() { return document.createElement('div'); },
    attachStamp() { return document.createElement('div'); },
  };
  require(path.join(staticJs, 'chat_media_render.js'));
  return window.MineruChatMediaRender;
}

function voiceRow(render, clientMsgId, tsSeconds) {
  const row = render.buildOwnerMediaRow('', tsSeconds, [{ media_id: id(1), kind: 'voice', duration_s: 3 }], clientMsgId);
  document.body.appendChild(row);
  const slot = row.querySelector('.chat-transcript');
  return () => (slot.hidden ? null : slot.textContent);
}

async function transcriptMarkers() {
  const render = attachRender();
  const now = Date.now() / 1000;
  const fresh = voiceRow(render, 'voiceclient01', now);
  const seen = { fresh: fresh() };
  render.applyDeliveryMarker({ undelivered: 'voiceclient01' });
  seen.afterUndelivered = fresh();
  render.applyDeliveryMarker({ delivered: 'voiceclient01' });
  seen.afterDelivered = fresh();
  const ending = voiceRow(render, 'voiceclient02', now - 600 + 0.3);
  seen.endingAtBuild = ending();
  await pause(600);
  seen.endingAfterWindow = ending();
  render.applyTranscript({ client_msg_id: 'voiceclient01', text: 'hello there' });
  render.applyDeliveryMarker({ undelivered: 'voiceclient01' });
  seen.transcriptSurvivesMarker = fresh();
  render.applyTranscript({ client_msg_id: 'voiceclient02', text: ' fence boards along the back\nyard.\n\nThen  the gate. ' });
  seen.flowing = ending();
  return seen;
}

const scenarios = { voiceCancelRace, voiceAutoStop, voiceLateTick, voiceEscape, trayByteCap, transcriptMarkers };
scenarios[scenario]().then((result) => { console.log(JSON.stringify(result)); process.exit(0); },
  (error) => { console.log(JSON.stringify({ error: String(error && error.stack || error) })); process.exit(1); });
