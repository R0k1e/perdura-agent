export type TooltipSide = "bottom" | "top";

type TooltipAttrs = {
  "aria-label": string;
  "data-tooltip": string;
  "data-tooltip-side"?: TooltipSide;
};

/**
 * Single authority for hover/focus help text. Spread onto any element to attach
 * the token-styled tooltip (see `[data-tooltip]` in primitives.css) plus the
 * matching accessible name. Replaces ad-hoc native `title=` on interactive
 * controls. Default side is bottom; pass "top" for elements near the viewport
 * bottom edge.
 */
export function tooltip(label: string, side: TooltipSide = "bottom"): TooltipAttrs {
  const attrs: TooltipAttrs = {
    "aria-label": label,
    "data-tooltip": label,
  };
  if (side === "top") {
    attrs["data-tooltip-side"] = "top";
  }
  return attrs;
}

type HintAttrs = { "data-tooltip"?: string };

/**
 * Hover/focus help that is not the control's name: extra detail on a control or
 * value whose own text or `aria-label` already names it (an absolute time, a
 * disabled reason). Same bubble as `tooltip()`, no accessible name added; an
 * absent or empty text attaches nothing.
 */
export function hint(text: string | null | undefined, side: TooltipSide = "bottom"): HintAttrs & { "data-tooltip-side"?: TooltipSide } {
  if (text === null || text === undefined || text.length === 0) {
    return {};
  }
  return side === "top" ? { "data-tooltip": text, "data-tooltip-side": "top" } : { "data-tooltip": text };
}

/**
 * Full-text tooltip for text the layout may cut short: the bubble shows the
 * element's own text, and only while that text is actually clipped (see
 * TooltipLayer). Replaces `title={sameText}` on ellipsised names and paths.
 */
export function whenTruncated(): { "data-tooltip-truncated": "" } {
  return { "data-tooltip-truncated": "" };
}
