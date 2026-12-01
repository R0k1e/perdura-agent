import { useCallback, useRef } from "react";

/**
 * The nearest ancestor whose own scrolling is what moves `node` up or down
 * when the document's layout changes around it — the element a scroll-anchor
 * correction should adjust. Falls back to the document's own scrolling element
 * when nothing between `node` and the document clips.
 */
export function nearestScrollableAncestor(node: Element): Element {
  let current = node.parentElement;
  while (current !== null) {
    const overflowY = getComputedStyle(current).overflowY;
    const canScrollY = overflowY === "auto" || overflowY === "scroll";
    if (canScrollY && current.scrollHeight > current.clientHeight) {
      return current;
    }
    current = current.parentElement;
  }
  return document.scrollingElement ?? document.documentElement;
}

/**
 * Single authority for the capture/restore math behind every scroll-anchored
 * disclosure in the dashboard: remember an element's viewport offset before a
 * caller-triggered layout change, then afterwards move the nearest scrollable
 * ancestor by exactly the offset that element drifted — undoing both the
 * shift a collapse/expand causes directly and the scrollTop clamp the browser
 * applies when a shrinking body pulls the max scroll position back below the
 * reader's current position.
 *
 * Intentionally does not prescribe *when* `capture`/`restore` run: a native
 * `<details>` toggle fires a synchronous DOM event, while a React-controlled
 * expand/collapse only settles in a later layout effect. Each caller wires the
 * pair to its own trigger; the element and the arithmetic are the only shared
 * knowledge. `restore` is a no-op unless a matching `capture` ran first, so it
 * is safe to call unconditionally from a handler that does not know whether a
 * capture preceded it.
 */
export function useScrollAnchor(): {
  capture: (node: Element | null) => void;
  restore: (node: Element | null) => void;
} {
  const beforeRef = useRef<number | null>(null);

  const capture = useCallback((node: Element | null) => {
    beforeRef.current = node === null ? null : node.getBoundingClientRect().top;
  }, []);

  const restore = useCallback((node: Element | null) => {
    const before = beforeRef.current;
    beforeRef.current = null;
    if (node === null || before === null) {
      return;
    }
    const delta = node.getBoundingClientRect().top - before;
    if (delta === 0) {
      return;
    }
    nearestScrollableAncestor(node).scrollTop += delta;
  }, []);

  return { capture, restore };
}
