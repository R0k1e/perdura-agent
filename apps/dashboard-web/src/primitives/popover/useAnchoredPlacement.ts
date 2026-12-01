import { autoUpdate, flip, offset, shift, size, useFloating, type Placement } from "@floating-ui/react";
import { useLayoutEffect, useState, type RefObject } from "react";

/** Placement only: consumers keep their own portal, focus and dismissal contracts. */
export function useAnchoredPlacement<T extends HTMLElement>({ open, anchorRef, placement = "bottom-start", matchAnchorWidth = true, maxHeight = 320, onOpenChange }: { open: boolean; anchorRef: RefObject<T | null>; placement?: Placement; matchAnchorWidth?: boolean; maxHeight?: number; onOpenChange?: (open: boolean) => void }) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => { setAnchor(anchorRef.current); }, [anchorRef, open]);
  const floating = useFloating({
    open, onOpenChange, placement, strategy: "fixed", elements: { reference: anchor }, whileElementsMounted: open ? autoUpdate : undefined,
    middleware: [offset(4), flip({ padding: 12 }), shift({ padding: matchAnchorWidth ? 0 : 12 }), size({ padding: 12, apply({ availableHeight, rects, elements }) { elements.floating.style.maxHeight = `${Math.max(0, Math.min(availableHeight, maxHeight))}px`; if (matchAnchorWidth) elements.floating.style.width = `${rects.reference.width}px`; } })],
  });
  useLayoutEffect(() => { if (open) void floating.update(); });
  return floating;
}
