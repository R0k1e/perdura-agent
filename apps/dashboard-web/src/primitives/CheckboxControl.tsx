import { Grid } from "@/primitives/StyleUtilities";
import { Check } from "@phosphor-icons/react";
import type { InputHTMLAttributes } from "react";

type CheckboxControlProps = Omit<
  InputHTMLAttributes<HTMLInputElement>,
  "children" | "className" | "type"
> & {
  wrapperClassName?: string;
};

export function CheckboxControl({
  wrapperClassName,
  ...inputProps
}: CheckboxControlProps) {
  const className = ["checkbox-control", wrapperClassName ?? ""].filter(Boolean).join(" ");

  return (
    <span className={className}>
      <input
        {...inputProps}
        className="checkbox-control__input"
        type="checkbox"
      />
      <Grid as="span" columns="implicit" aria-hidden="true" className="checkbox-control__visual">
        <Check size={12} weight="bold" />
      </Grid>
    </span>
  );
}
