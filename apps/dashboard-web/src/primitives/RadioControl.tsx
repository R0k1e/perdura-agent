import { Grid } from "@/primitives/StyleUtilities";
import type { InputHTMLAttributes } from "react";

type RadioControlProps = Omit<
  InputHTMLAttributes<HTMLInputElement>,
  "children" | "className" | "type"
> & {
  wrapperClassName?: string;
};

export function RadioControl({
  wrapperClassName,
  ...inputProps
}: RadioControlProps) {
  const className = ["radio-control", wrapperClassName ?? ""].filter(Boolean).join(" ");

  return (
    <span className={className}>
      <input
        {...inputProps}
        className="radio-control__input"
        type="radio"
      />
      <Grid as="span" columns="implicit" aria-hidden="true" className="radio-control__visual" />
    </span>
  );
}
