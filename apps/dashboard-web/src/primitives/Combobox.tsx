import { Grid } from "@/primitives/StyleUtilities";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { CaretDown } from "@phosphor-icons/react";
import { Button } from "@/primitives/Button";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";

export type ComboboxOption = {
  /** The text the field takes when the option is chosen. */
  readonly value: string;
  /** What the option reads as; defaults to the value. */
  readonly label?: string;
};

export type ComboboxProps = {
  readonly allowCustom: boolean;
  readonly ariaLabel: string;
  readonly disabled?: boolean;
  /** Shown in the list in place of options when candidates could not be read. */
  readonly errorMessage?: string | null;
  readonly emptyMessage: string;
  readonly loading?: boolean;
  readonly loadingMessage: string;
  readonly onChange: (value: string) => void;
  /** The value is final: a listed or custom value was chosen, or Enter was pressed on a closed list. */
  readonly onSubmit?: () => void;
  readonly options: readonly ComboboxOption[];
  readonly placeholder?: string;
  readonly toggleLabel: string;
  /** Row text for a typed value that is not in the list; only used with `allowCustom`. */
  readonly useCustomLabel: (value: string) => string;
  readonly value: string;
};

type Row = { readonly kind: "option"; readonly option: ComboboxOption } | { readonly kind: "custom"; readonly value: string };

/** Case-insensitive match on label or value; an empty query keeps every option. */
export function filterComboboxOptions(options: readonly ComboboxOption[], query: string): readonly ComboboxOption[] {
  const needle = query.trim().toLowerCase();
  if (needle === "") return options;
  return options.filter((option) => (option.label ?? option.value).toLowerCase().includes(needle) || option.value.toLowerCase().includes(needle));
}

/**
 * Single authority for a text field with a candidate list. Opening it (focus,
 * click or the chevron) lists every candidate with the current one highlighted;
 * the list narrows only once the person types. Without `allowCustom` the field
 * holds only a listed value and reverts on blur; with it a typed value is the
 * value, offered as a trailing "use" row.
 */
export function Combobox(props: ComboboxProps) {
  const { allowCustom, disabled = false, errorMessage = null, loading = false, onChange, options, value } = props;
  const listboxId = useId();
  const fieldRef = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [text, setText] = useState(value);
  const [filtering, setFiltering] = useState(false);
  const [active, setActive] = useState(0);

  // The field shows the committed value whenever the person is not typing.
  useEffect(() => { if (!filtering) setText(value); }, [value, filtering]);

  const rows = useMemo<readonly Row[]>(() => {
    const listed = (filtering ? filterComboboxOptions(options, text) : options).map((option): Row => ({ kind: "option", option }));
    const typed = text.trim();
    if (allowCustom && filtering && typed !== "" && !options.some((option) => option.value === typed)) {
      return [...listed, { kind: "custom", value: typed }];
    }
    return listed;
  }, [allowCustom, filtering, options, text]);

  function show() {
    if (disabled) return;
    if (!open) {
      const current = options.findIndex((option) => option.value === value);
      setActive(current >= 0 ? current : 0);
      setOpen(true);
    }
  }
  function close() {
    setOpen(false);
    setFiltering(false);
  }
  function pick(row: Row) {
    const next = row.kind === "option" ? row.option.value : row.value;
    setText(next);
    onChange(next);
    close();
    props.onSubmit?.();
  }

  useEffect(() => {
    if (!open) return;
    document.getElementById(`${listboxId}-${active}`)?.scrollIntoView({ block: "nearest" });
  }, [active, listboxId, open]);

  function onKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!open) { show(); return; }
      if (rows.length === 0) return;
      const step = event.key === "ArrowDown" ? 1 : -1;
      setActive((current) => (current + step + rows.length) % rows.length);
    } else if (event.key === "Enter") {
      const row = rows[active];
      if (open && row !== undefined) { event.preventDefault(); pick(row); }
      else props.onSubmit?.();
    } else if (event.key === "Escape" && open) {
      event.preventDefault();
      setText(value);
      close();
    }
  }

  const failed = errorMessage !== null;
  const stateLine = loading ? props.loadingMessage : failed ? errorMessage : rows.length === 0 ? props.emptyMessage : null;
  return (
    <div className="combobox" ref={fieldRef}>
      <input
        aria-autocomplete="list"
        aria-controls={listboxId}
        aria-activedescendant={open && rows.length > 0 ? `${listboxId}-${active}` : undefined}
        aria-expanded={open}
        aria-label={props.ariaLabel}
        autoComplete="off"
        className="field combobox__input"
        disabled={disabled}
        onBlur={() => {
          close();
          setText(value);
        }}
        onChange={(event) => {
          setText(event.target.value);
          setFiltering(true);
          setActive(0);
          setOpen(true);
          if (allowCustom) onChange(event.target.value);
        }}
        onClick={show}
        onFocus={show}
        onKeyDown={onKeyDown}
        placeholder={props.placeholder}
        role="combobox"
        type="text"
        value={text}
      />
      <Grid as="button" columns="implicit"
        aria-label={props.toggleLabel}
        className="combobox__toggle"
        disabled={disabled}
        onClick={() => (open ? close() : show())}
        // Keeps the input focused, so the blur above does not close the list first.
        onMouseDown={(event) => event.preventDefault()}
        tabIndex={-1}
        type="button"
      >
        <CaretDown aria-hidden="true" size={13} />
      </Grid>
      <AnchoredPopover anchorRef={fieldRef} className="combobox-popover" id={listboxId} matchAnchorWidth={false} onDismiss={close} open={open} role="listbox">
        {stateLine === null ? null : <div className="popover-empty" role="status">{stateLine}</div>}
        {rows.map((row, index) => {
          const current = row.kind === "option" && row.option.value === value;
          return (
            <Button
              variant="option"
              aria-selected={index === active}
              className={`combobox-option${current ? " is-current" : ""}${row.kind === "custom" ? " is-custom" : ""}`}
              data-value={row.kind === "option" ? row.option.value : row.value}
              id={`${listboxId}-${index}`}
              key={row.kind === "option" ? `o:${row.option.value}` : "custom"}
              onClick={() => pick(row)}
              onMouseDown={(event) => event.preventDefault()}
              role="option"
            >
              {row.kind === "custom" ? (
                <span className="combobox-option__label">{props.useCustomLabel(row.value)}</span>
              ) : (
                <>
                  <span className="combobox-option__label">{row.option.label ?? row.option.value}</span>
                  {row.option.label === undefined || row.option.label === row.option.value ? null : (
                    <span className="combobox-option__description">{row.option.value}</span>
                  )}
                </>
              )}
            </Button>
          );
        })}
      </AnchoredPopover>
    </div>
  );
}
