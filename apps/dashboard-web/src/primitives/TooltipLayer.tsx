import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { CSSProperties } from "react";
import { createPortal } from "react-dom";

// Kept clear of the viewport's own edge even when the anchor sits right against
// it — a narrow column (the right column, ~344px wide) routinely does. Matches
// the visual breathing room `.tooltip-layer`'s own padding already gives the
// text on every other side.
const VIEWPORT_EDGE_PADDING_PX = 8;

type TooltipSideName = "top" | "bottom";

const ANCHOR_SELECTOR = "[data-tooltip], [data-tooltip-truncated]";

/** Clipped when the element, or the nearest ancestor that hides overflow, holds more than it shows. */
function isClipped(element: Element): boolean {
  for (let node: Element | null = element; node !== null && node !== document.body; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (style.overflowX !== "visible" || style.overflowY !== "visible") {
      return node.scrollWidth > node.clientWidth + 1 || node.scrollHeight > node.clientHeight + 1;
    }
  }
  return false;
}

type TooltipView = {
  text: string;
  side: TooltipSideName;
  x: number;
  y: number;
};

// Single fixed-position tooltip surface for the whole app. It observes any element
// carrying a [data-tooltip] attribute (produced by tooltip() in ./tooltip.ts) via
// delegated pointer/focus listeners and renders one bubble in a body portal, so the
// bubble is never clipped by an ancestor's overflow (the rail and center panel both
// clip) — replacing the former CSS ::after pseudo-bubble and its per-toolbar
// right-alignment hacks. Mount once at the app root.
export function TooltipLayer() {
  const [view, setView] = useState<TooltipView | null>(null);
  const bubbleRef = useRef<HTMLDivElement | null>(null);
  // Horizontal correction on top of the anchor-centered position below, so a
  // long sentence never runs past the viewport's own edge. `x` centers the
  // bubble on the anchor; an anchor near an edge (the ~344px right column is
  // flush against the window's right edge) would otherwise center a bubble
  // that is wider than the room left on that side, running its far edge off
  // screen — invisible, not wrapped, since nothing but the viewport was ever
  // clipping it (`.tooltip-layer` is a fixed-position body portal specifically
  // so no ancestor's `overflow` can clip it; see the comment below). Computed
  // from the bubble's own rendered width (`offsetWidth`, unaffected by the
  // `translate()` that positions it) after each new anchor/text commits, so
  // it accounts for however wide *this* sentence actually wrapped, not a
  // worst-case guess.
  const [edgeShiftPx, setEdgeShiftPx] = useState(0);

  useLayoutEffect(() => {
    if (view === null || bubbleRef.current === null) {
      return;
    }
    const half = bubbleRef.current.offsetWidth / 2;
    const naturalLeft = view.x - half;
    const naturalRight = view.x + half;
    const viewportWidth = window.innerWidth;
    if (naturalRight > viewportWidth - VIEWPORT_EDGE_PADDING_PX) {
      setEdgeShiftPx(viewportWidth - VIEWPORT_EDGE_PADDING_PX - naturalRight);
    } else if (naturalLeft < VIEWPORT_EDGE_PADDING_PX) {
      setEdgeShiftPx(VIEWPORT_EDGE_PADDING_PX - naturalLeft);
    } else {
      setEdgeShiftPx(0);
    }
  }, [view]);

  useEffect(() => {
    let anchor: Element | null = null;

    const positionFor = (element: Element): TooltipView | null => {
      const text = element.hasAttribute("data-tooltip")
        ? element.getAttribute("data-tooltip")
        : isClipped(element) ? element.textContent?.trim() ?? null : null;
      if (text === null || text.length === 0) {
        return null;
      }
      const side: TooltipSideName =
        element.getAttribute("data-tooltip-side") === "top" ? "top" : "bottom";
      const rect = element.getBoundingClientRect();
      return {
        text,
        side,
        x: rect.left + rect.width / 2,
        y: side === "top" ? rect.top : rect.bottom,
      };
    };

    const openFor = (target: EventTarget | null) => {
      const element =
        target instanceof Element ? target.closest(ANCHOR_SELECTOR) : null;
      if (element === null || element === anchor) {
        return;
      }
      const next = positionFor(element);
      if (next === null) {
        return;
      }
      anchor = element;
      setView(next);
    };

    const closeFor = (target: EventTarget | null, related: EventTarget | null) => {
      const element =
        target instanceof Element ? target.closest(ANCHOR_SELECTOR) : null;
      if (element === null || element !== anchor) {
        return;
      }
      // Ignore moves that stay within the same anchor.
      if (related instanceof Node && element.contains(related)) {
        return;
      }
      anchor = null;
      setView(null);
    };

    const dismiss = () => {
      if (anchor === null) {
        return;
      }
      anchor = null;
      setView(null);
    };

    // Focus shows help only when the browser marks it visible (keyboard focus):
    // a dialog focusing its close control, or returning focus to the control
    // that opened it after a click, would otherwise leave a bubble behind.
    const focusVisible = (target: EventTarget | null) => target instanceof Element && target.matches(":focus-visible");
    const onPointerOver = (event: PointerEvent) => openFor(event.target);
    // Pressing a control acts on it; its help stops applying, and a dialog it
    // opens would otherwise keep a bubble the pointer never leaves.
    const onPointerDown = () => dismiss();
    const onPointerOut = (event: PointerEvent) =>
      closeFor(event.target, event.relatedTarget);
    const onFocusIn = (event: FocusEvent) => {
      if (focusVisible(event.target)) openFor(event.target);
      else dismiss();
    };
    const onFocusOut = (event: FocusEvent) =>
      closeFor(event.target, event.relatedTarget);
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        dismiss();
      }
    };

    document.addEventListener("pointerover", onPointerOver, true);
    document.addEventListener("pointerout", onPointerOut, true);
    document.addEventListener("pointerdown", onPointerDown, true);
    document.addEventListener("focusin", onFocusIn, true);
    document.addEventListener("focusout", onFocusOut, true);
    document.addEventListener("keydown", onKeyDown, true);
    // Any scroll or resize invalidates the cached anchor rect — hide rather than drift.
    window.addEventListener("scroll", dismiss, true);
    window.addEventListener("resize", dismiss, true);

    return () => {
      document.removeEventListener("pointerover", onPointerOver, true);
      document.removeEventListener("pointerout", onPointerOut, true);
      document.removeEventListener("pointerdown", onPointerDown, true);
      document.removeEventListener("focusin", onFocusIn, true);
      document.removeEventListener("focusout", onFocusOut, true);
      document.removeEventListener("keydown", onKeyDown, true);
      window.removeEventListener("scroll", dismiss, true);
      window.removeEventListener("resize", dismiss, true);
    };
  }, []);

  if (view === null) {
    return null;
  }

  return createPortal(
    <div
      className={`tooltip-layer is-${view.side}${view.text.includes("\n") ? " is-multiline" : ""}`}
      ref={bubbleRef}
      role="tooltip"
      style={
        {
          left: view.x,
          top: view.y,
          "--tooltip-edge-shift": `${edgeShiftPx}px`,
        } as CSSProperties
      }
    >
      {view.text}
    </div>,
    document.body,
  );
}
