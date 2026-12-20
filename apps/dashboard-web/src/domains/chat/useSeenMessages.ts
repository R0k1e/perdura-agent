import { useEffect, useRef, type RefObject } from "react";

/** How long a Message stays in view before the reader has seen it. */
export const SEEN_DWELL_MS = 1000;

// A Message is in view when this share of it is, or when it covers this share of
// the viewport: a Message taller than the viewport can never be shown whole.
const VISIBLE_SHARE = 0.6;
const THRESHOLDS = Array.from({ length: 11 }, (_, codeRun) => codeRun / 10);
const MESSAGE_ROW = "[data-chat-message-id]";

function inView(entry: IntersectionObserverEntry): boolean {
  if (!entry.isIntersecting) return false;
  const viewportHeight = entry.rootBounds?.height ?? Number.POSITIVE_INFINITY;
  return entry.intersectionRatio >= VISIBLE_SHARE || entry.intersectionRect.height >= VISIBLE_SHARE * viewportHeight;
}

/**
 * Reports each Message row inside `viewportRef` once it has stayed in view for
 * the dwell while the page is visible. Rows the window mounts later are observed
 * as they appear; a hidden conversation has no row in view.
 */
export function useSeenMessages(viewportRef: RefObject<HTMLElement | null>, onSeen: ((messageId: string) => void) | undefined, resetKey: string): void {
  const onSeenRef = useRef(onSeen);
  onSeenRef.current = onSeen;
  const enabled = onSeen !== undefined;
  useEffect(() => {
    const viewport = viewportRef.current;
    if (!enabled || viewport === null || typeof IntersectionObserver === "undefined" || typeof MutationObserver === "undefined") return undefined;
    const visible = new Set<Element>();
    const timers = new Map<Element, ReturnType<typeof setTimeout>>();
    const stop = (row: Element) => {
      const timer = timers.get(row);
      if (timer === undefined) return;
      clearTimeout(timer);
      timers.delete(row);
    };
    const start = (row: Element) => {
      if (timers.has(row) || document.visibilityState !== "visible") return;
      timers.set(row, setTimeout(() => {
        timers.delete(row);
        const messageId = row.getAttribute("data-chat-message-id");
        if (messageId !== null && messageId !== "" && visible.has(row) && document.visibilityState === "visible") onSeenRef.current?.(messageId);
      }, SEEN_DWELL_MS));
    };
    const intersection = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (inView(entry)) {
          visible.add(entry.target);
          start(entry.target);
        } else {
          visible.delete(entry.target);
          stop(entry.target);
        }
      }
    }, { root: viewport, threshold: THRESHOLDS });
    const rowsIn = (node: Element) => [...(node.matches(MESSAGE_ROW) ? [node] : []), ...node.querySelectorAll(MESSAGE_ROW)];
    rowsIn(viewport).forEach((row) => intersection.observe(row));
    const mutations = new MutationObserver((records) => {
      for (const record of records) {
        record.addedNodes.forEach((node) => { if (node instanceof Element) rowsIn(node).forEach((row) => intersection.observe(row)); });
        record.removedNodes.forEach((node) => {
          if (!(node instanceof Element)) return;
          for (const row of rowsIn(node)) {
            intersection.unobserve(row);
            visible.delete(row);
            stop(row);
          }
        });
      }
    });
    mutations.observe(viewport, { childList: true, subtree: true });
    const onVisibility = () => {
      if (document.visibilityState === "visible") visible.forEach(start);
      else [...timers.keys()].forEach(stop);
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      mutations.disconnect();
      intersection.disconnect();
      [...timers.keys()].forEach(stop);
    };
  }, [enabled, viewportRef, resetKey]);
}
