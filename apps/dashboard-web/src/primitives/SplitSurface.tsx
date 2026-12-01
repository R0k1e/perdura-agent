import { Grid, Stack } from "@/primitives/StyleUtilities";
import type { ComponentProps, HTMLAttributes, PropsWithChildren } from "react";

// Two panes for local browsing or for reading a document alongside its details.
type SplitSurfaceProps = PropsWithChildren<{
  compactMode?: "stacked" | "master-detail";
  layout?: "rail-detail" | "document" | "conversation";
  detailOpen?: boolean;
} & HTMLAttributes<HTMLDivElement>>;

type SplitSurfacePaneProps = PropsWithChildren<{
  as?: "aside" | "section";
  className?: string;
  kind: "rail" | "detail";
  label?: string;
} & HTMLAttributes<HTMLElement> & (
  | { flow?: undefined; gap?: never }
  | { flow: "grid" | "stack"; gap?: ComponentProps<typeof Grid>["gap"] }
)>;

const PANE_KIND_CLASS = {
  detail: "rail-detail-pane--detail",
  rail: "rail-detail-pane--rail",
} as const;

function classes(...values: Array<string | undefined>): string {
  return values.filter((value) => value !== undefined).join(" ");
}

export function SplitSurface({
  children,
  className,
  compactMode = "stacked",
  layout = "rail-detail",
  detailOpen = false,
  ...element
}: SplitSurfaceProps) {
  return (
    <Grid align="stretch" columns="implicit" gap="normal"
      {...element}
      className={classes("rail-detail-surface", className)}
      data-compact-mode={compactMode}
      data-detail-open={detailOpen}
      data-layout={layout}
    >
      {children}
    </Grid>
  );
}

export function SplitSurfacePane({
  as,
  children,
  className,
  kind,
  label,
  flow,
  gap,
  ...element
}: SplitSurfacePaneProps) {
  const Pane = as ?? (label === undefined ? "div" : "section");
  const props = {
    ...element,
    children,
    "aria-label": label,
    className: classes("rail-detail-pane", PANE_KIND_CLASS[kind], className),
  };
  if (flow === "grid") return <Grid as={Pane} columns="implicit" gap={gap} {...props} />;
  if (flow === "stack") return <Stack as={Pane} gap={gap ?? "0"} {...props} />;
  return <Pane {...props} />;
}
