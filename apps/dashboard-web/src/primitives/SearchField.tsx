import { MagnifyingGlass, X } from "@phosphor-icons/react";
import { useRef } from "react";
import type {
  ChangeEventHandler,
  InputHTMLAttributes,
  KeyboardEventHandler,
  Ref,
} from "react";
import { Button } from "@/primitives/Button";

// Whether Enter and the clear affordance are wired at all is the caller's
// choice, but the two travel together: a clear action with no accessible name
// would be an icon-only button screen readers cannot describe, so a caller
// that wants either must supply both.
type SearchFieldClearProps =
  | { readonly onClear?: undefined; readonly clearAriaLabel?: undefined }
  | { readonly onClear: () => void; readonly clearAriaLabel: string };

export type SearchFieldProps = Omit<
  InputHTMLAttributes<HTMLInputElement>,
  "onChange" | "type"
> &
  SearchFieldClearProps & {
    readonly ariaLabel: string;
    readonly onChange: ChangeEventHandler<HTMLInputElement>;
    readonly inputRef?: Ref<HTMLInputElement>;
    // Enter's outcome. The field itself has no notion of "results" — the
    // caller decides what Enter does (jump to a top match, submit a server
    // query, ...) and this is only the wiring that guarantees Enter is never
    // silently swallowed by an input with nothing to submit to.
    readonly onSubmit?: () => void;
  };

/**
 * Shared search input chrome. Callers own the query state and accessibility
 * copy; this primitive owns the icon, focus affordance, input geometry, the
 * clear affordance, and Enter's wiring to `onSubmit`.
 */
export function SearchField({
  ariaLabel,
  className,
  clearAriaLabel,
  id,
  inputRef,
  onChange,
  onClear,
  onKeyDown,
  onSubmit,
  placeholder,
  value,
  ...inputProps
}: SearchFieldProps) {
  const ownInputRef = useRef<HTMLInputElement | null>(null);
  const classes = [
    className,
    "search-field",
  ]
    .filter((entry): entry is string => entry !== undefined && entry !== "")
    .join(" ");
  const hasValue = typeof value === "string" && value.length > 0;
  const handleKeyDown: KeyboardEventHandler<HTMLInputElement> = (event) => {
    onKeyDown?.(event);
    if (event.key === "Enter" && onSubmit !== undefined) {
      event.preventDefault();
      onSubmit();
    }
  };
  function setInputRef(node: HTMLInputElement | null) {
    ownInputRef.current = node;
    if (typeof inputRef === "function") {
      inputRef(node);
      return;
    }
    if (inputRef !== null && inputRef !== undefined) {
      inputRef.current = node;
    }
  }
  return (
    <label aria-label={ariaLabel} className={classes} htmlFor={id}>
      <MagnifyingGlass aria-hidden="true" className="search-field-icon" size={15} />
      <input
        {...inputProps}
        aria-label={ariaLabel}
        id={id}
        onChange={onChange}
        onKeyDown={handleKeyDown}
        placeholder={placeholder}
        ref={setInputRef}
        type="search"
        value={value}
      />
      {onClear !== undefined && hasValue ? (
        <Button
          aria-label={clearAriaLabel}
          className="search-field-clear"
          onClick={(event) => {
            // The label would otherwise forward this click to the input as a
            // focus toggle; the field must end up focused (not blurred) so
            // typing can continue immediately after clearing.
            event.preventDefault();
            onClear();
            ownInputRef.current?.focus();
          }}
          variant="icon"
        >
          <X aria-hidden="true" size={12} />
        </Button>
      ) : null}
    </label>
  );
}
