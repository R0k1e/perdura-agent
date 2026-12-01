import { useAnchoredPlacement } from "./useAnchoredPlacement";
import { useOwnedModalPortal } from "@/primitives/dialog/useModalFocusBoundary";
import type { HTMLAttributes, ReactNode, RefObject } from "react";
import {
  FloatingPortal,
  useDismiss,
  useInteractions,
} from "@floating-ui/react";
import type { Placement } from "@floating-ui/react";

const POPOVER_LAYER_ID = "popover-layer-root";

type AnchoredPopoverProps<T extends HTMLElement> = Pick<
  HTMLAttributes<HTMLDivElement>,
  "role" | "id" | "aria-label" | "onPointerEnter" | "onPointerLeave"
> & {
  open: boolean;
  anchorRef: RefObject<T | null>;
  onDismiss: () => void;
  matchAnchorWidth?: boolean;
  maxHeight?: number;
  placement?: Placement;
  className?: string;
  children: ReactNode;
};

function surfaceClassName(className: string | undefined): string {
  return className === undefined ? "popover-surface" : `popover-surface ${className}`;
}

/**
 * Single authority for anchored dropdown surfaces. Positions `children` against
 * `anchorRef` with viewport collision handling (flip when the preferred side lacks
 * room, shift to stay on-screen, clamp height to available space) and portals them
 * out of the DOM so no scroll-container ancestor can clip the surface. Owns only
 * placement, portaling, and outside-press / Escape dismissal; interaction and a11y
 * roles stay with the consumer.
 */
export function AnchoredPopover<T extends HTMLElement>({
  open,
  anchorRef,
  onDismiss,
  matchAnchorWidth = true,
  maxHeight = 320,
  placement = "bottom-start",
  className,
  children,
  role,
  id,
  "aria-label": ariaLabel,
  onPointerEnter,
  onPointerLeave,
}: AnchoredPopoverProps<T>) {
  const { refs, floatingStyles, context } = useAnchoredPlacement({ open, anchorRef, placement, matchAnchorWidth, maxHeight, onOpenChange: next => { if (!next) onDismiss(); } });

  useOwnedModalPortal(refs.floating.current, open, onDismiss);
  const dismiss = useDismiss(context, { outsidePress: true, escapeKey: true });
  const { getFloatingProps } = useInteractions([dismiss]);

  if (!open) {
    return null;
  }

  return (
    <FloatingPortal id={POPOVER_LAYER_ID}>
      <div
        ref={refs.setFloating}
        onKeyDown={(event) => { if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); onDismiss(); } }}
        style={floatingStyles}
        {...getFloatingProps({ className: surfaceClassName(className), role, id, "aria-label": ariaLabel, onPointerEnter, onPointerLeave })}
      >
        {children}
      </div>
    </FloatingPortal>
  );
}
