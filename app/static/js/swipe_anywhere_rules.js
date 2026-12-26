/*
 * When a touch that starts past the left-edge strip may become a back swipe (iOS 26's
 * content-area back swipe: a rightward pan anywhere in the content goes back).
 *
 * Shared by chat_outer_pane.js and shell_edge_back.js; the drag itself is edge_swipe_drag.js,
 * which takes ANYWHERE_SWIPE as its lock settings and anywhereLockAllowed as its allowLock.
 *
 *   - Never from a field (caret drag, selection), an open long-press menu, the photo viewer,
 *     an iframe or embed (their touches never reach us anyway), or while text is selected.
 *   - Never where an element under the finger scrolls sideways and is not at its left edge:
 *     the right swipe scrolls it back first, like a horizontal scroll view on iOS.
 *   - A touch that rested ~350 ms before moving is a long press, not a swipe.
 *   - Never while the page is pinch-zoomed: a one-finger drag then pans the zoomed page.
 *   - Buttons and links are fine starting points: a tap stays a tap, and the engine swallows
 *     the click after a drag.
 */
(function () {
  'use strict';

  // The axis rule mirrors the bubble's left reply swipe (12 px, |dx| > 1.5 x |dy|), so the two read alike.
  // 13 px, not 12: the bubble's long press gives up only past 12 px, so it is always gone by the lock.
  const ANYWHERE_SWIPE = { lockDistancePx: 13, maxSlope: 1 / 1.5, maxHoldMs: 350 };
  const ZOOMED_SCALE = 1.01;
  // Fields keep their drag (caret, selection); open menus and the viewer own their touches.
  const ANYWHERE_SKIP_SELECTOR = 'input, textarea, select, [contenteditable], iframe, embed, '
    + '.chat-selectable, .chat-action-menu, .chat-action-backdrop, .chat-viewer';

  function selectionIsActive() {
    const selection = window.getSelection ? window.getSelection() : null;
    return !!(selection && !selection.isCollapsed);
  }

  // True when some element between the touch and `boundary` scrolls sideways and is not at its
  // left edge: a right swipe there scrolls it back, as on iOS, instead of going back.
  function insideScrolledContent(node, boundary) {
    for (let el = node; el && el !== boundary && el.nodeType === 1; el = el.parentElement) {
      if (el.scrollWidth > el.clientWidth + 1 && el.scrollLeft > 0) {
        const overflowX = window.getComputedStyle(el).overflowX;
        if (overflowX === 'auto' || overflowX === 'scroll') return true;
      }
    }
    return false;
  }

  function pageIsZoomed() {
    return !!(window.visualViewport && window.visualViewport.scale > ZOOMED_SCALE);
  }

  function canStartAnywhere(event, boundary, extraSkipSelector) {
    const target = event.target;
    if (pageIsZoomed()) return false;
    if (!target || !target.closest) return false;
    if (target.closest(ANYWHERE_SKIP_SELECTOR)) return false;
    if (extraSkipSelector && target.closest(extraSkipSelector)) return false;
    if (selectionIsActive()) return false;
    return !insideScrolledContent(target, boundary);
  }

  // A long press may have opened a menu or begun a selection while the finger rested.
  function anywhereLockAllowed() {
    return !pageIsZoomed() && !selectionIsActive() && !document.querySelector('.chat-action-menu');
  }

  window.MineruSwipeAnywhere = { ANYWHERE_SWIPE, canStartAnywhere, anywhereLockAllowed };
})();
