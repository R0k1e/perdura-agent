import { forwardRef } from "react";
import type { ButtonHTMLAttributes } from "react";

/**
 * Ordinary skins share the `.btn` box; `size` owns its geometry. Tabs retain
 * their own tab box with the same size choices.
 */
export type SizedButtonVariant =
  | "chip"
  | "danger"
  | "default"
  | "ghost"
  | "link"
  | "primary"
  | "secondary"
  | "tab";

/**
 * Variants that own their whole box and take it from somewhere other than the
 * size axis — a fixed chrome square (`icon`, `icon-danger`), a fixed menu-row
 * hit area (`option`), the content height of the row they sit in (`row`), or the
 * rail's own row token (`tree`). There is no smaller version of any of them, so
 * they carry no `size`: the stylesheet has never had a rule to apply, and a
 * `size` accepted here would be a promise nothing keeps.
 */
export type FixedButtonVariant = "icon" | "icon-danger" | "option" | "row" | "tree";

export type ButtonVariant = FixedButtonVariant | SizedButtonVariant;
export type ButtonSize = "default" | "sm";

const VARIANT_CLASS: Readonly<Record<ButtonVariant, string>> = {
  default: "btn",
  chip: "btn btn--chip",
  danger: "btn btn--danger",
  "icon-danger": "btn btn--icon btn--danger",
  ghost: "btn btn--ghost",
  link: "btn btn--ghost btn--link",
  icon: "btn btn--icon",
  option: "btn btn--option",
  primary: "btn btn--primary",
  secondary: "btn btn--secondary",
  row: "btn btn--row",
  tab: "tab",
  tree: "tree-node-row",
};

function buildClassName(variant: ButtonVariant, size: ButtonSize, className: string | undefined): string {
  const sizeClass = size === "sm" ? " btn--sm" : "";
  return className === undefined ? `${VARIANT_CLASS[variant]}${sizeClass}` : `${VARIANT_CLASS[variant]}${sizeClass} ${className}`;
}

export type ButtonProps = Omit<ButtonHTMLAttributes<HTMLButtonElement>, "type"> & {
  type?: "button" | "reset" | "submit";
} & (
    | { size?: ButtonSize; variant?: SizedButtonVariant }
    | { size?: never; variant: FixedButtonVariant }
  );

/**
 * Single authority for every clickable `<button>` in the dashboard. Defaults to
 * `type="button"` so callers never have to remember to opt out of implicit form
 * submission. Structural variants (`row`, `tab`, and `tree`) retain the shared
 * focus and DOM contract while delegating their geometry to the owning primitive
 * — `tab` still selects a size within the box `.tab` gives it, which is why it
 * is a `SizedButtonVariant` while `row` and `tree` are not.
 * Forwards `ref` to the underlying `<button>` element so callers needing DOM access
 * (roving-tabindex focus management, measurement, imperative focus) never have to
 * fall back to a native `<button>` to get it.
 *
 * `variant` and `size` are independent only over the variants that share the
 * button box, and the props say so: a `FixedButtonVariant` owns its geometry
 * outright and takes no `size`. The pair used to be presented as fully
 * orthogonal while the stylesheet quietly disagreed — `.btn--icon` and
 * `.btn--sm` both declaring `min-height` and `padding` at equal specificity —
 * so `size="sm"` on such a variant was accepted, emitted a class, and changed
 * nothing.
 */
export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { className, size = "default", type = "button", variant = "default", ...rest },
  ref,
) {
  return <button className={buildClassName(variant, size, className)} ref={ref} type={type} {...rest} />;
});
