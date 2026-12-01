import { Grid, Stack } from "@/primitives/StyleUtilities";
import type {
  AnchorHTMLAttributes,
  ButtonHTMLAttributes,
  HTMLAttributes,
  ReactNode,
} from "react";
import { Button } from "@/primitives/Button";

export type LeafCardTone = "active" | "danger" | "done" | "neutral" | "wait";

type LeafCardSharedProps = {
  band?: boolean;
  children: ReactNode;
  className?: string;
  contentClassName?: string;
  selected?: boolean;
  tone?: LeafCardTone;
};

type LeafCardButtonProps = LeafCardSharedProps &
  Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children" | "className"> & {
    as: "button";
  };

type LeafCardAnchorProps = LeafCardSharedProps &
  Omit<AnchorHTMLAttributes<HTMLAnchorElement>, "children" | "className"> & {
    as: "a";
  };

type LeafCardArticleProps = LeafCardSharedProps &
  Omit<HTMLAttributes<HTMLElement>, "children" | "className"> & {
    as: "article";
  };

type LeafCardDivProps = LeafCardSharedProps &
  Omit<HTMLAttributes<HTMLDivElement>, "children" | "className"> & {
    as?: "div";
  };

type LeafCardProps =
  | LeafCardAnchorProps
  | LeafCardButtonProps
  | LeafCardArticleProps
  | LeafCardDivProps;

function buildLeafCardClassName({
  className,
  band,
  selected,
  tone,
}: {
  className?: string;
  band: boolean;
  selected: boolean;
  tone: LeafCardTone;
}): string {
  return [
    "perdura-leaf-card",
    `is-tone-${tone}`,
    band ? "has-band" : "",
    selected ? "is-selected" : "",
    className,
  ]
    .filter(Boolean)
    .join(" ");
}

function buildLeafCardContentClassName(contentClassName?: string): string {
  return ["perdura-leaf-card__content", contentClassName].filter(Boolean).join(" ");
}

function renderLeafCardChildren(
  children: ReactNode,
  contentClassName?: string,
) {
  return (
    <Stack gap="0" className="perdura-leaf-card__frame">
      <span aria-hidden="true" className="perdura-leaf-card__stripe" />
      <Grid columns="implicit" className="perdura-leaf-card__panel">
        <div className={buildLeafCardContentClassName(contentClassName)}>{children}</div>
      </Grid>
    </Stack>
  );
}

export function LeafCard(props: LeafCardProps) {
  const band = props.band ?? false;
  const selected = props.selected ?? false;
  const tone = props.tone ?? "neutral";

  if (props.as === "a") {
    const {
      as: _as,
      band: _band,
      children,
      className,
      contentClassName,
      selected: _selected,
      tone: _tone,
      ...anchorProps
    } = props;
    return (
      <a
        {...anchorProps}
        className={buildLeafCardClassName({ band, className, selected, tone })}
      >
        {renderLeafCardChildren(children, contentClassName)}
      </a>
    );
  }

  if (props.as === "button") {
    const {
      as: _as,
      band: _band,
      children,
      className,
      contentClassName,
      selected: _selected,
      tone: _tone,
      ...buttonProps
    } = props;
    return (
      <Button
        {...buttonProps}
        className={buildLeafCardClassName({ band, className, selected, tone })}
        variant="row"
      >
        {renderLeafCardChildren(children, contentClassName)}
      </Button>
    );
  }

  if (props.as === "article") {
    const {
      as: _as,
      band: _band,
      children,
      className,
      contentClassName,
      selected: _selected,
      tone: _tone,
      ...articleProps
    } = props;
    return (
      <article
        {...articleProps}
        className={buildLeafCardClassName({ band, className, selected, tone })}
      >
        {renderLeafCardChildren(children, contentClassName)}
      </article>
    );
  }

  const {
    as: _as,
    band: _band,
    children,
    className,
    contentClassName,
    selected: _selected,
    tone: _tone,
    ...divProps
  } = props;
  return (
    <div
      {...divProps}
      className={buildLeafCardClassName({ band, className, selected, tone })}
    >
      {renderLeafCardChildren(children, contentClassName)}
    </div>
  );
}
