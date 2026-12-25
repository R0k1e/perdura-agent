import { Grid, Stack } from "@/primitives/StyleUtilities";
import type { ButtonHTMLAttributes, HTMLAttributes, ReactNode } from "react";
import { Button } from "@/primitives/Button";

export type LeafCardTone = "active" | "danger" | "done" | "neutral" | "wait";

type LeafCardProps = {
  band?: boolean;
  children: ReactNode;
  className?: string;
  contentClassName?: string;
  selected?: boolean;
  tone?: LeafCardTone;
} & (
  | ({ as: "button" } & Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children" | "className">)
  | ({ as?: "article" } & Omit<HTMLAttributes<HTMLElement>, "children" | "className">)
);

function classes(...parts: ReadonlyArray<string | false | undefined>): string {
  return parts.filter(Boolean).join(" ");
}

export function LeafCard({
  band = false,
  children,
  className,
  contentClassName,
  selected = false,
  tone = "neutral",
  ...element
}: LeafCardProps) {
  const cardClassName = classes(
    "perdura-leaf-card",
    `is-tone-${tone}`,
    band && "has-band",
    selected && "is-selected",
    className,
  );
  const frame = (
    <Stack gap="0" className="perdura-leaf-card__frame">
      <span aria-hidden="true" className="perdura-leaf-card__stripe" />
      <Grid columns="implicit" className="perdura-leaf-card__panel">
        <div className={classes("perdura-leaf-card__content", contentClassName)}>{children}</div>
      </Grid>
    </Stack>
  );
  if (element.as === "button") {
    const { as: _as, ...button } = element;
    return <Button {...button} className={cardClassName} variant="row">{frame}</Button>;
  }
  const { as: Block = "div", ...block } = element;
  return <Block {...block} className={cardClassName}>{frame}</Block>;
}
