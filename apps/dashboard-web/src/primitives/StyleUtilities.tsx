import type { ComponentPropsWithRef, ElementType } from "react";

const gapClasses = {
  "0": "wa-gap-0",
  tight: "wa-gap-2xs",
  normal: "wa-gap-s",
  loose: "wa-gap-l",
  page: "wa-gap-2xl",
  "tight-normal": "layout-gap-tight-normal",
  "tight-loose": "layout-gap-tight-loose",
};
type Gap = keyof typeof gapClasses;
type ElementProps<Tag extends ElementType> = {
  as?: Tag;
} & Omit<ComponentPropsWithRef<Tag>, "as" | "className"> & { className?: string };

type Alignment = "start" | "end" | "center" | "stretch" | "baseline";
type Justification = "start" | "end" | "center" | "space-between" | "space-around" | "space-evenly";

function layout(defaultClass: string) {
  return function Layout<Tag extends ElementType = "div">({
    as, gap, align, justify, wrap, className, ...props
  }: ElementProps<Tag> & {
    gap?: Gap;
    align?: Alignment;
    justify?: Justification;
    wrap?: "wrap" | "nowrap";
  }) {
    const Element = as ?? "div";
    return <Element {...props} className={[defaultClass, gap && gapClasses[gap], align && `wa-align-items-${align}`, justify && `wa-justify-content-${justify}`, wrap && `wa-flex-${wrap}`, className].filter(Boolean).join(" ")} />;
  };
}

export const Stack = layout("wa-stack");
export const Cluster = layout("wa-cluster");
export const Split = layout("wa-split");
export const Flank = layout("wa-flank");
export const Row = layout("layout-row");
export const Inline = layout("layout-inline");
export function Grid<Tag extends ElementType = "div">({
  as, columns, gap, align, className, ...props
}: ElementProps<Tag> & { gap?: Gap; columns?: "single" | "implicit"; align?: Alignment }) {
  const Element = as ?? "div";
  const grid = columns === "implicit" ? "layout-grid" : "wa-grid";
  return <Element {...props} className={[grid, gap && gapClasses[gap], align && `wa-align-items-${align}`, columns === "single" && "layout-grid-single", className].filter(Boolean).join(" ")} />;
}

const roleClasses = {
  heading: "wa-heading-l",
  body: "wa-body-s",
  caption: "wa-caption-xs",
  metadata: "perdura-text-metadata",
  supporting: "perdura-text-supporting",
  prose: "perdura-text-prose",
  label: "perdura-text-label",
  tag: "perdura-text-tag",
};

const toneClasses = {
  quiet: "wa-color-text-quiet",
  normal: "wa-color-text-normal",
  loud: "perdura-text-loud",
  secondary: "perdura-text-secondary",
  tertiary: "perdura-text-tertiary",
};

const weightClasses = {
  regular: "perdura-text-regular",
  medium: "perdura-text-medium",
  semibold: "perdura-text-semibold",
};

export function Text<Tag extends ElementType = "span">({
  as, role, tone, weight, truncate, className, ...props
}: { as?: Tag } & Omit<ElementProps<Tag>, "as" | "role"> & {
  role?: keyof typeof roleClasses;
  tone?: keyof typeof toneClasses;
  weight?: keyof typeof weightClasses;
  truncate?: boolean;
}) {
  const Element = as ?? "span";
  const classes = [role && roleClasses[role], tone && toneClasses[tone], weight && weightClasses[weight], truncate && "wa-text-truncate", className];
  return <Element {...props} className={classes.filter(Boolean).join(" ")} />;
}
