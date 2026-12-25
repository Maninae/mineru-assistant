/*
 * Touch actions on chat bubbles (touch screens only; desktop keeps its native
 * right-click and drag-select).
 *
 *   - Long press (~450 ms) on any bubble, Mineru's or Owen's: the bubble dips
 *     while held, then a small action menu opens next to it:
 *       Copy         the whole message (assistant: its markdown source)
 *       Copy code    only when the press was on a code block
 *       Copy link    only when the press was on a link
 *       Quote        "> quoted text" into the composer, then focus it
 *       Select text  turns native selection on for that bubble and selects it,
 *                    so iOS's own handles and Copy callout take over
 *   - Swipe a bubble left (Telegram's reply gesture): past the threshold it
 *     quotes that message into the composer.
 *
 * Why the CSS turns native selection off on touch bubbles: iOS's own long-press
 * (selection + callout + link preview) would fight the menu. "Select text"
 * gives it back per bubble (.chat-selectable) until the selection leaves it.
 *
 * - touchstart/touchmove are passive (scrolling stays native). Only touchend is
 *   non-passive: after a long press or a reply swipe it cancels the click, so a
 *   link under the finger does not open as well.
 * - Swipes never start on code blocks or tables (they scroll sideways) or in
 *   the left-edge strip (chat_outer_pane.js owns that swipe).
 * - Quote writes #chat-input and dispatches `input`, the same path as typing,
 *   so the composer's own grow / Send-button logic runs; nothing is sent.
 *   With the composer locked (passphrase mode) Quote is not offered.
 * - Media hook (set by chat_media_render.js on photo grids, videos, voice notes):
 *   mineruCopySource '' hides Copy, mineruQuoteSource is what Quote and the swipe
 *   quote, mineruSelectable === false hides Select text.
 */
(function () {
  'use strict';

  const LONG_PRESS_MS = 450;
  const PRESS_FEEDBACK_DELAY_MS = 120;   // a quick tap should not flash the pressed state
  const MOVE_CANCEL_PX = 10;
  const LEFT_EDGE_ZONE_PX = 24;
  const SWIPE_DECIDE_PX = 12;             // movement before a touch picks an axis
  const SWIPE_AXIS_RATIO = 1.5;           // |dx| must beat |dy| by this to count as sideways
  const SWIPE_REPLY_MIN_PX = 64;
  const SWIPE_MAX_TRAVEL_PX = 84;
  const QUOTE_MAX_CHARS = 280;
  const TOAST_MS = 1400;
  const MENU_GAP_PX = 8;
  const MENU_MARGIN_PX = 10;
  const NO_SWIPE_SELECTOR = 'pre, .chat-table-wrap';

  function isTouchScreen() {
    return window.matchMedia('(hover: none) and (pointer: coarse)').matches;
  }

  function clamp(value, low, high) { return Math.max(low, Math.min(high, value)); }

  // The full text of a message, for Copy: assistant bubbles keep their markdown source.
  function messageSource(bubble) {
    if (typeof bubble.mineruCopySource === 'string') return bubble.mineruCopySource;
    return bubble.innerText || bubble.textContent || '';
  }

  // Selected text inside this bubble, or ''.
  function selectionInside(bubble) {
    const selection = window.getSelection ? window.getSelection() : null;
    if (!selection || selection.isCollapsed || !bubble.contains(selection.anchorNode)) return '';
    return selection.toString();
  }

  // What Quote and the reply swipe quote: a media bubble names itself, text bubbles quote their text.
  function quoteSource(bubble) {
    if (typeof bubble.mineruQuoteSource === 'string') return bubble.mineruQuoteSource;
    return bubble.innerText;
  }

  // Every line break a textarea or a reader may honour (CRLF, CR, VT, FF, NEL, U+2028, U+2029) becomes \n
  // before each line is prefixed, so no part of a quoted caption can read as the owner's own line.
  const LINE_BREAKS = /\r\n?|[\u000b\u000c\u0085\u2028\u2029]/g;

  function buildQuote(text) {
    let body = String(text || '').replace(LINE_BREAKS, '\n').replace(/\n{3,}/g, '\n\n').trim();
    const characters = Array.from(body);   // code points, so an emoji is never cut in half
    if (characters.length > QUOTE_MAX_CHARS) {
      body = characters.slice(0, QUOTE_MAX_CHARS).join('').replace(/\s+\S*$/, '') + '…';
    }
    return body.split('\n').map(function (line) { return line ? '> ' + line : '>'; }).join('\n') + '\n\n';
  }

  function attach(options) {
    const { scroller, input, copyText } = options;
    let press = null;          // the touch being tracked
    let fingerDown = false;    // a scroll counts as the user's only while a finger is on the list
    let menu = null;
    let backdrop = null;
    let toast = null;
    let toastTimer = 0;

    function composerAcceptsQuote() {
      return !input.hidden && !input.disabled;
    }

    function quoteIntoComposer(text) {
      if (!composerAcceptsQuote()) return showToast('Unlock to reply');
      const quote = buildQuote(text);
      input.value = quote + input.value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.focus();
      input.setSelectionRange(quote.length, quote.length);
    }

    // ---- feedback toast ----------------------------------------------------

    function showToast(text) {
      if (!toast) {
        toast = document.createElement('div');
        toast.className = 'chat-toast';
        toast.setAttribute('role', 'status');
        toast.setAttribute('aria-live', 'polite');
        document.body.appendChild(toast);
      }
      toast.textContent = text;
      // Follow the visible viewport when the keyboard has panned the page.
      toast.style.marginTop = (window.visualViewport ? window.visualViewport.offsetTop : 0) + 'px';
      toast.classList.add('visible');
      window.clearTimeout(toastTimer);
      toastTimer = window.setTimeout(function () { toast.classList.remove('visible'); }, TOAST_MS);
    }

    function copyAndConfirm(text) {
      copyText(text).then(function () { showToast('Copied'); }, function () { showToast('Copy failed'); });
    }

    // ---- select-text mode --------------------------------------------------

    function startSelecting(bubble) {
      // A focused composer would keep the keyboard up with nowhere for keystrokes to go.
      if (document.activeElement === input) input.blur();
      bubble.classList.add('chat-selectable');
      const selection = window.getSelection ? window.getSelection() : null;
      if (!selection) return;
      const range = document.createRange();
      range.selectNodeContents(bubble);
      selection.removeAllRanges();
      selection.addRange(range);
    }

    // Selection mode ends once the selection leaves (or collapses inside) the bubble.
    document.addEventListener('selectionchange', function () {
      const open = scroller.querySelectorAll('.chat-selectable');
      if (!open.length) return;
      const selection = window.getSelection();
      open.forEach(function (bubble) {
        if (!selection || selection.isCollapsed || !bubble.contains(selection.anchorNode)) {
          bubble.classList.remove('chat-selectable');
        }
      });
    });

    // ---- action menu -------------------------------------------------------

    function closeMenu() {
      if (!menu) return;
      const hadFocus = menu.contains(document.activeElement);
      menu.remove();
      backdrop.remove();
      menu = null;
      backdrop = null;
      scroller.querySelectorAll('.chat-menu-target').forEach(function (node) {
        node.classList.remove('chat-menu-target');
        if (hadFocus) node.focus({ preventScroll: true });   // VoiceOver lands back on the message
      });
    }

    // Leaving the chat: no menu, no pending press, no selection mode left behind.
    function closeAll() {
      cancelPress();
      closeMenu();
      const selecting = scroller.querySelectorAll('.chat-selectable');
      selecting.forEach(function (bubble) { bubble.classList.remove('chat-selectable'); });
      const selection = window.getSelection ? window.getSelection() : null;
      if (selecting.length && selection && scroller.contains(selection.anchorNode)) selection.removeAllRanges();
    }

    function menuItem(label, action) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'chat-action-item';
      button.setAttribute('role', 'menuitem');
      button.textContent = label;
      button.addEventListener('click', function () {
        closeMenu();
        action();
      });
      return button;
    }

    function openMenu(bubble, pressTarget) {
      closeMenu();
      const code = pressTarget.closest('pre');
      const link = pressTarget.closest('a[href]');
      const items = [];
      const source = messageSource(bubble);
      if (source.trim()) items.push(menuItem('Copy', function () { copyAndConfirm(source); }));
      if (code && bubble.contains(code)) {
        items.push(menuItem('Copy code', function () { copyAndConfirm(code.innerText); }));
      }
      if (link && bubble.contains(link)) {
        items.push(menuItem('Copy link', function () { copyAndConfirm(link.href); }));
      }
      if (composerAcceptsQuote()) {
        items.push(menuItem('Quote', function () { quoteIntoComposer(quoteSource(bubble)); }));
      }
      if (bubble.mineruSelectable !== false) items.push(menuItem('Select text', function () { startSelecting(bubble); }));
      if (!items.length) return;

      backdrop = document.createElement('div');
      backdrop.className = 'chat-action-backdrop';
      // touchstart is enough to dismiss: the tap must not also land on what is underneath.
      backdrop.addEventListener('touchstart', function (event) { event.preventDefault(); closeMenu(); });
      backdrop.addEventListener('click', closeMenu);
      menu = document.createElement('div');
      menu.className = 'chat-action-menu';
      menu.setAttribute('role', 'menu');
      menu.setAttribute('aria-label', 'Message actions');
      items.forEach(function (item) { menu.appendChild(item); });
      document.body.appendChild(backdrop);
      document.body.appendChild(menu);
      bubble.classList.add('chat-menu-target');
      bubble.setAttribute('tabindex', '-1');   // focusable by script only, so focus can return here
      placeMenu(bubble);
      // Focus the first item for VoiceOver, unless that would close the keyboard the user is typing on.
      if (!(document.activeElement && document.activeElement.closest && document.activeElement.closest('.chat-composer'))) {
        menu.firstChild.focus({ preventScroll: true });
      }
      menu.addEventListener('focusout', function (event) {
        if (menu && event.relatedTarget && !menu.contains(event.relatedTarget)) closeMenu();
      });
    }

    // Below the bubble when it fits, else above it, kept inside the visible viewport.
    function placeMenu(bubble) {
      const rect = bubble.getBoundingClientRect();
      const vv = window.visualViewport;
      const viewTop = vv ? vv.offsetTop : 0;
      const viewLeft = vv ? vv.offsetLeft : 0;
      const viewHeight = vv ? vv.height : window.innerHeight;
      const viewWidth = vv ? vv.width : window.innerWidth;
      const width = menu.offsetWidth;
      const height = menu.offsetHeight;
      const ownerSide = !!bubble.closest('.chat-row.owner');
      const left = ownerSide ? rect.right - width : rect.left;
      let top = rect.bottom + MENU_GAP_PX;
      if (top + height > viewTop + viewHeight - MENU_MARGIN_PX) top = rect.top - MENU_GAP_PX - height;
      top = clamp(top, viewTop + MENU_MARGIN_PX, viewTop + viewHeight - MENU_MARGIN_PX - height);
      menu.style.left = clamp(left, viewLeft + MENU_MARGIN_PX, viewLeft + viewWidth - MENU_MARGIN_PX - width) + 'px';
      menu.style.top = top + 'px';
    }

    document.addEventListener('keydown', function (event) { if (event.key === 'Escape') closeMenu(); });
    window.addEventListener('hashchange', closeMenu);
    document.addEventListener('visibilitychange', closeMenu);
    // Only the user's own scroll closes it: a streaming reply's pin-to-bottom also fires scroll.
    scroller.addEventListener('scroll', function () { if (fingerDown) closeMenu(); }, { passive: true });
    scroller.addEventListener('touchstart', function () { fingerDown = true; }, { passive: true });
    scroller.addEventListener('touchend', function () { fingerDown = false; }, { passive: true });
    scroller.addEventListener('touchcancel', function () { fingerDown = false; }, { passive: true });
    if (window.visualViewport) window.visualViewport.addEventListener('resize', closeMenu);

    // ---- touch tracking ----------------------------------------------------

    function clearPressVisuals(current) {
      window.clearTimeout(current.timer);
      window.clearTimeout(current.feedbackTimer);
      current.bubble.classList.remove('chat-pressing');
    }

    function endSwipe(current) {
      current.bubble.classList.remove('chat-swiping');
      current.bubble.style.transform = '';
      const row = current.bubble.closest('.chat-row');
      if (row) row.classList.remove('chat-reply-armed');
    }

    function cancelPress() {
      if (!press) return;
      clearPressVisuals(press);
      if (press.swiping) endSwipe(press);
      press = null;
    }

    scroller.addEventListener('touchstart', function (event) {
      cancelPress();
      if (!isTouchScreen() || event.touches.length !== 1) return;
      const target = event.target;
      const bubble = target.closest ? target.closest('.chat-bubble') : null;
      if (!bubble || bubble.classList.contains('chat-selectable')) return;
      const touch = event.touches[0];
      const current = {
        bubble, target, x: touch.clientX, y: touch.clientY, dx: 0,
        fired: false, axis: '', swiping: false,
        canSwipe: touch.clientX > LEFT_EDGE_ZONE_PX && !target.closest(NO_SWIPE_SELECTOR),
      };
      current.feedbackTimer = window.setTimeout(function () { bubble.classList.add('chat-pressing'); },
        PRESS_FEEDBACK_DELAY_MS);
      current.timer = window.setTimeout(function () {
        if (press !== current) return;
        current.fired = true;
        bubble.classList.remove('chat-pressing');
        openMenu(bubble, target);
      }, LONG_PRESS_MS);
      press = current;
    }, { passive: true });

    scroller.addEventListener('touchmove', function (event) {
      if (!press || press.fired) return;
      if (event.touches.length !== 1) return cancelPress();
      const touch = event.touches[0];
      const dx = touch.clientX - press.x;
      const dy = touch.clientY - press.y;
      if (Math.abs(dx) > MOVE_CANCEL_PX || Math.abs(dy) > MOVE_CANCEL_PX) clearPressVisuals(press);
      if (!press.axis && (Math.abs(dx) > SWIPE_DECIDE_PX || Math.abs(dy) > SWIPE_DECIDE_PX)) {
        const sideways = press.canSwipe && dx < 0 && Math.abs(dx) > Math.abs(dy) * SWIPE_AXIS_RATIO;
        press.axis = sideways ? 'x' : 'y';
        if (!sideways) { press = null; return; }   // a scroll: leave the touch alone
        press.swiping = true;
        press.bubble.classList.add('chat-swiping');
      }
      if (!press.swiping) return;
      press.dx = clamp(dx, -SWIPE_MAX_TRAVEL_PX, 0);
      press.bubble.style.transform = 'translateX(' + press.dx + 'px)';
      const row = press.bubble.closest('.chat-row');
      if (row) row.classList.toggle('chat-reply-armed', press.dx <= -SWIPE_REPLY_MIN_PX);
    }, { passive: true });

    scroller.addEventListener('touchend', function (event) {
      const current = press;
      press = null;
      if (!current) return;
      clearPressVisuals(current);
      if (current.fired) {
        event.preventDefault();   // no click: a link under the finger must not open too
        return;
      }
      if (!current.swiping) return;
      event.preventDefault();
      const replied = current.dx <= -SWIPE_REPLY_MIN_PX;
      endSwipe(current);
      if (replied) quoteIntoComposer(quoteSource(current.bubble));
    }, { passive: false });

    scroller.addEventListener('touchcancel', cancelPress, { passive: true });

    // Android / emulated long-press fires contextmenu; the action menu replaces it on touch.
    scroller.addEventListener('contextmenu', function (event) {
      const bubble = event.target.closest ? event.target.closest('.chat-bubble') : null;
      if (bubble && isTouchScreen() && !bubble.classList.contains('chat-selectable')) event.preventDefault();
    });

    return { close: closeAll };
  }

  window.MineruChatBubbleActions = { attach, buildQuote };
})();
