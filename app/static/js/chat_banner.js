/*
 * Slim, dismissible "turn on notifications" banner at the top of the chat.
 *
 * Shown when replies could not reach this device while it is away:
 *   unsubscribed -> "Get a notification when a reply arrives" + Turn on (push.js flow)
 *   unsupported  -> on iOS outside the installed app: how to install it
 *   denied       -> where to re-allow it in Settings
 * Hidden when subscribed, or once dismissed (remembered per device).
 */
(function () {
  'use strict';

  const DISMISS_KEY = 'mineru-chat-push-banner-dismissed';

  function looksLikeIos() {
    return /iPhone|iPad|iPod/.test(navigator.userAgent)
      || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  }

  function isDismissed() {
    try { return window.localStorage.getItem(DISMISS_KEY) === '1'; } catch (_) { return false; }
  }

  function dismiss(banner) {
    try { window.localStorage.setItem(DISMISS_KEY, '1'); } catch (_) { /* private mode */ }
    banner.hidden = true;
  }

  async function refresh(banner) {
    const push = window.MineruPush;
    if (!push || typeof push.status !== 'function' || isDismissed()) {
      banner.hidden = true;
      return;
    }
    const state = await push.status();
    if (banner.dataset.disabled === '1') { banner.hidden = true; return; } // chat became unavailable meanwhile
    const El = window.MineruChatRender.el;
    banner.innerHTML = '';
    let message = '';
    if (state === 'unsubscribed') message = 'Get a notification when a reply arrives.';
    else if (state === 'denied') message = 'Notifications are off for this app in Settings.';
    else if (state === 'unsupported' && looksLikeIos()) message = 'Add to Home Screen to get reply notifications.';
    if (!message) {
      banner.hidden = true;
      return;
    }
    const text = El('span', 'chat-banner-text', message);
    banner.appendChild(text);
    if (state === 'unsubscribed') {
      const turnOn = El('button', 'chat-banner-action', 'Turn on');
      turnOn.type = 'button';
      turnOn.addEventListener('click', function () {
        turnOn.disabled = true;
        push.enable().then(function () {
          banner.hidden = true;
        }).catch(function (err) {
          turnOn.disabled = false;
          text.textContent = (err && err.userMessage) || 'Could not turn on notifications.';
        });
      });
      banner.appendChild(turnOn);
    }
    const close = El('button', 'chat-banner-close', '×');
    close.type = 'button';
    close.setAttribute('aria-label', 'Dismiss');
    close.addEventListener('click', function () { dismiss(banner); });
    banner.appendChild(close);
    banner.hidden = false;
  }

  window.MineruChatBanner = { refresh };
})();
