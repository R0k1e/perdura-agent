import { Grid } from "@/primitives/StyleUtilities";
import { useId } from "react";
import type { KeyboardEvent } from "react";

// Copy is always caller-supplied (never `t()` inside a primitive, mirroring
// Select.tsx). Either `label` or `ariaLabel` names the field.
type TextFieldProps = {
  readonly ariaLabel?: string;
  readonly disabled?: boolean;
  readonly hint?: string;
  readonly label?: string;
  readonly maxLength?: number;
  readonly multiline?: boolean;
  readonly onChange: (value: string) => void;
  readonly onSubmit?: (value: string) => void;
  readonly placeholder?: string;
  readonly rows?: number;
  readonly value: string;
};

/** Single authority for single-line and multi-line text entry. */
export function TextField({
  ariaLabel,
  disabled = false,
  hint,
  label,
  maxLength,
  multiline = false,
  onChange,
  onSubmit,
  placeholder,
  rows,
  value,
}: TextFieldProps) {
  if (label === undefined && ariaLabel === undefined) {
    throw new Error(
      "TextField: either `label` or `ariaLabel` is required so the field has an accessible name (primitives/TextField.tsx — got neither).",
    );
  }

  const controlId = useId();

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>) {
    if (event.key !== "Enter" || multiline || onSubmit === undefined) {
      return;
    }
    event.preventDefault();
    onSubmit(value);
  }

  const shared = {
    "aria-label": label === undefined ? ariaLabel : undefined,
    disabled,
    id: controlId,
    maxLength,
    onKeyDown: handleKeyDown,
    placeholder,
    value,
  };
  const control = (
    <div className="text-field__control-row">
      {multiline ? (
        <textarea {...shared} className="field text-field__control field--area" onChange={(event) => onChange(event.currentTarget.value)} rows={rows ?? 4} />
      ) : (
        <input {...shared} className="field text-field__control" onChange={(event) => onChange(event.currentTarget.value)} type="text" />
      )}
      {maxLength === undefined ? null : (
        <span className="text-field__counter">
          {value.length}/{maxLength}
        </span>
      )}
    </div>
  );

  return (
    <div className="text-field">
      {label === undefined ? (
        control
      ) : (
        <Grid as="label" columns="implicit" gap="tight" className="field-block" htmlFor={controlId}>
          <span>{label}</span>
          {control}
        </Grid>
      )}
      {hint === undefined ? null : <small className="text-field__hint">{hint}</small>}
    </div>
  );
}
