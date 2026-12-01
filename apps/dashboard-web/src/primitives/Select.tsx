import { Grid } from "@/primitives/StyleUtilities";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { CaretDown, MagnifyingGlass } from "@phosphor-icons/react";
import { hint, whenTruncated, type TooltipSide } from "@/primitives/tooltip";
import { Button } from "@/primitives/Button";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";

export type SelectOption<Value extends string> = {
  readonly description?: string;
  // Per-option variant of the whole-Select `disabled` prop: the option is a
  // legitimate member of the set but not currently choosable (e.g. it would
  // match nothing). Omitted/false means selectable, matching every existing
  // call site that never set this field.
  readonly disabled?: boolean;
  readonly group?: string;
  readonly label: string;
  readonly value: Value;
};

// Copy is always caller-supplied (never `t()` inside a primitive): a generic
// picker has no domain to draw catalog keys from, and every string here is a
// prop precisely so the eslint copy-authority gate has nothing literal to flag.
type SelectSearchProps =
  | { readonly searchable?: false }
  | {
      readonly emptySearchMessage: string;
      readonly searchLabel: string;
      readonly searchable: true;
    };

export type SelectProps<Value extends string> = SelectSearchProps & {
  readonly ariaLabel?: string;
  readonly ariaLabelledBy?: string;
  readonly ariaDescribedBy?: string;
  readonly disabled?: boolean;
  readonly emptyOptionsMessage: string;
  readonly label?: string;
  readonly triggerHint?: { readonly text: string; readonly side?: TooltipSide };
  readonly matchAnchorWidth?: boolean;
  readonly onChange: (value: Value) => void;
  readonly options: readonly SelectOption<Value>[];
  readonly pinCurrentValue?: boolean;
  // Each option reads as its label over a one-line description, wider than the trigger.
  readonly describedOptions?: boolean;
  readonly placeholder: string;
  readonly value: Value | null;
};

type GroupedRow<Value extends string> = {
  readonly group: string | undefined;
  readonly rows: ReadonlyArray<{ readonly index: number; readonly option: SelectOption<Value> }>;
};

/** Case-insensitive label match; pure so it is exercised directly by tests. */
export function filterSelectOptions<Value extends string>(
  options: readonly SelectOption<Value>[],
  query: string,
): readonly SelectOption<Value>[] {
  const normalizedQuery = query.trim().toLowerCase();
  if (normalizedQuery === "") {
    return options;
  }
  return options.filter((option) => option.label.toLowerCase().includes(normalizedQuery));
}

/** Moves the option matching `value` to the front, leaving every other ordering untouched. */
export function pinSelectedOption<Value extends string>(
  options: readonly SelectOption<Value>[],
  value: Value | null,
): readonly SelectOption<Value>[] {
  if (value === null) {
    return options;
  }
  const current = options.find((option) => option.value === value);
  if (current === undefined) {
    return options;
  }
  return [current, ...options.filter((option) => option !== current)];
}

/** Buckets options by `group` in first-seen order; `undefined` groups render without a heading. */
export function groupSelectOptions<Value extends string>(
  options: readonly SelectOption<Value>[],
): readonly GroupedRow<Value>[] {
  const rows: Array<{ group: string | undefined; rows: Array<{ index: number; option: SelectOption<Value> }> }> = [];
  options.forEach((option, index) => {
    const lastRow = rows.at(-1);
    if (lastRow !== undefined && lastRow.group === option.group) {
      lastRow.rows.push({ index, option });
      return;
    }
    rows.push({ group: option.group, rows: [{ index, option }] });
  });
  return rows;
}

/** Scans `[start, end]` (inclusive) in `step` direction for the first index `isOptionDisabled` rejects. */
function firstEnabledIndex(
  start: number,
  end: number,
  step: 1 | -1,
  isOptionDisabled: (index: number) => boolean,
): number | null {
  for (let index = start; step > 0 ? index <= end : index >= end; index += step) {
    if (!isOptionDisabled(index)) {
      return index;
    }
  }
  return null;
}

/**
 * Clamped (non-wrapping) listbox index navigation. `null` means "no reachable
 * destination" — either there are no visible options, or every option between
 * the current position and the bound in the requested direction is disabled —
 * the two cases in which a keypress cannot move anywhere. `isOptionDisabled`
 * defaults to "nothing is disabled" so every pre-existing caller is unaffected.
 */
export function nextSelectIndex(
  key: string,
  currentIndex: number,
  optionCount: number,
  isOptionDisabled: (index: number) => boolean = () => false,
): number | null {
  if (optionCount <= 0) {
    return null;
  }
  if (key === "Home") {
    return firstEnabledIndex(0, optionCount - 1, 1, isOptionDisabled);
  }
  if (key === "End") {
    return firstEnabledIndex(optionCount - 1, 0, -1, isOptionDisabled);
  }
  if (key === "ArrowDown") {
    return firstEnabledIndex(Math.min(currentIndex + 1, optionCount - 1), optionCount - 1, 1, isOptionDisabled);
  }
  if (key === "ArrowUp") {
    return firstEnabledIndex(Math.max(currentIndex - 1, 0), 0, -1, isOptionDisabled);
  }
  return null;
}

function optionDomId(listboxId: string, index: number): string {
  return `${listboxId}-option-${index}`;
}

const TYPEAHEAD_RESET_MS = 500;

/**
 * Single authority for constrained single-choice pickers. Renders as an
 * in-app popover rather than a native `<select>` so search, grouping, and
 * per-option secondary text all fit — a system menu cannot host any of them.
 * Built on `AnchoredPopover` for placement/portal/dismiss; this component
 * owns only listbox semantics (roles, activedescendant, keyboard) on top.
 */
export function Select<Value extends string>(props: SelectProps<Value>) {
  const {
    ariaLabel,
    ariaLabelledBy,
    ariaDescribedBy,
    disabled = false,
    emptyOptionsMessage,
    label,
    triggerHint,
    matchAnchorWidth = false,
    onChange,
    options,
    pinCurrentValue = false,
    placeholder,
    describedOptions = false,
    value,
  } = props;

  // Guarded here rather than left implicit: an accessible name is a hard
  // requirement for a listbox trigger, and every existing call site supplies
  // one, so a missing one is a caller mistake worth failing on immediately.
  if (label === undefined && ariaLabel === undefined) {
    throw new Error(
      "Select: either `label` or `ariaLabel` is required so the trigger has an accessible name (primitives/Select.tsx Select — got neither).",
    );
  }

  const controlId = useId();
  const listboxId = useId();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const typeaheadBuffer = useRef({ text: "", resetAt: 0 });

  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);

  const isSearchable = props.searchable === true;
  const hasOptions = options.length > 0;
  const effectiveDisabled = disabled || !hasOptions;
  const hasGroups = options.some((option) => option.group !== undefined);
  const selectedOption = options.find((option) => option.value === value);

  const searchFiltered = useMemo(
    () => (isSearchable ? filterSelectOptions(options, query) : options),
    [isSearchable, options, query],
  );
  const visibleOptions = useMemo(
    () => (pinCurrentValue && !hasGroups ? pinSelectedOption(searchFiltered, value) : searchFiltered),
    [hasGroups, pinCurrentValue, searchFiltered, value],
  );
  const groupedRows = useMemo(() => groupSelectOptions(visibleOptions), [visibleOptions]);

  // Positional, not identity-based: `groupSelectOptions` carries each option's
  // original `visibleOptions` index through unchanged, so this predicate is
  // the single lookup every index-driven codepath below shares.
  function isOptionDisabled(index: number): boolean {
    return visibleOptions[index]?.disabled === true;
  }

  useEffect(() => {
    if (!open) {
      return;
    }
    const currentIndex = value === null ? -1 : visibleOptions.findIndex((option) => option.value === value);
    // A currently-selected option that has since become disabled must still be
    // reachable here (it is real state, not a destination the user navigated
    // to), so only the "no selection yet" fallback route around disabled rows.
    const fallbackIndex = nextSelectIndex("Home", -1, visibleOptions.length, isOptionDisabled) ?? 0;
    setActiveIndex(currentIndex >= 0 ? currentIndex : fallbackIndex);
    if (isSearchable) {
      searchInputRef.current?.focus();
    }
    // Only re-anchors when the popover transitions open; live filtering while
    // open re-derives `visibleOptions` without forcing the highlight to jump.
    // eslint has no exhaustive-deps rule enabled in this project (eslint.config.js
    // scopes the sole gate to UI-copy), so this dependency list is intentional
    // rather than a suppressed warning.
  }, [open]);

  useEffect(() => {
    if (!open || activeIndex >= visibleOptions.length) {
      return;
    }
    document.getElementById(optionDomId(listboxId, activeIndex))?.scrollIntoView?.({ block: "nearest" });
  }, [activeIndex, listboxId, open, visibleOptions.length]);

  function openPopover() {
    if (effectiveDisabled) {
      return;
    }
    setQuery("");
    setOpen(true);
  }

  function closePopover() {
    setOpen(false);
    setQuery("");
    triggerRef.current?.focus();
  }

  function commit(option: SelectOption<Value>) {
    // Reached both by option-button clicks (blocked below by the native
    // `disabled` attribute already) and by Enter on a highlighted option —
    // the highlight can rest on a disabled option that is the current value
    // (see the `open` effect above), so this guard is the only thing standing
    // between that case and re-committing a disabled option via the keyboard.
    if (option.disabled === true) {
      return;
    }
    onChange(option.value);
    closePopover();
  }

  function handleNavigationKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape") {
      if (!open) {
        return;
      }
      event.preventDefault();
      closePopover();
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp" || event.key === "Home" || event.key === "End") {
      event.preventDefault();
      if (!open) {
        openPopover();
        return;
      }
      // Functional update: two keypresses dispatched before React re-renders
      // (batched, e.g. fast repeat) must each advance from the other's
      // result, not both read the same pre-batch `activeIndex`.
      setActiveIndex(
        (current) => nextSelectIndex(event.key, current, visibleOptions.length, isOptionDisabled) ?? current,
      );
      return;
    }
    if (event.key === "Enter") {
      if (!open) {
        return;
      }
      event.preventDefault();
      const target = visibleOptions[activeIndex];
      if (target !== undefined) {
        commit(target);
      }
    }
  }

  function handleTriggerKeyDown(event: KeyboardEvent<HTMLButtonElement>) {
    handleNavigationKeyDown(event);
    if (event.defaultPrevented || event.key.length !== 1 || event.metaKey || event.ctrlKey || event.altKey) {
      return;
    }
    const now = Date.now();
    const buffer = typeaheadBuffer.current.resetAt < now ? event.key : typeaheadBuffer.current.text + event.key;
    typeaheadBuffer.current = { text: buffer, resetAt: now + TYPEAHEAD_RESET_MS };
    const normalizedBuffer = buffer.toLowerCase();
    const matchIndex = visibleOptions.findIndex(
      (option, index) => !isOptionDisabled(index) && option.label.toLowerCase().startsWith(normalizedBuffer),
    );
    if (matchIndex === -1) {
      return;
    }
    if (!open) {
      setQuery("");
      setOpen(true);
    }
    setActiveIndex(matchIndex);
  }

  const activeDescendant = open && visibleOptions.length > 0 ? optionDomId(listboxId, activeIndex) : undefined;

  const trigger = (
    <Button
      ref={triggerRef}
      variant="row"
      aria-controls={listboxId}
      aria-expanded={open}
      aria-haspopup="listbox"
      aria-label={label === undefined ? ariaLabel : undefined}
      aria-labelledby={ariaLabelledBy}
      aria-describedby={ariaDescribedBy}
      aria-activedescendant={activeDescendant}
      className="field select__control is-compact is-block select-trigger"
      disabled={effectiveDisabled}
      id={controlId}
      onClick={() => (open ? closePopover() : openPopover())}
      onKeyDown={handleTriggerKeyDown}
      type="button"
      {...(triggerHint === undefined ? {} : hint(triggerHint.text, triggerHint.side))}
    >
      <span className="select-trigger__value" {...(triggerHint === undefined ? whenTruncated() : {})}>
        {selectedOption === undefined ? placeholder : selectedOption.label}
      </span>
      <span className="select-trigger__measure" aria-hidden="true">
        {hasOptions ? options.map(option => <span key={option.value} data-label={option.label} />) : <span data-label={placeholder} />}
      </span>
    </Button>
  );

  const emptyReason = !hasOptions ? (
    <small className="select-empty-reason">{emptyOptionsMessage}</small>
  ) : null;

  return (
    <div className="select is-block">
      {label === undefined ? null : (
        <Grid as="label" align="center" columns="implicit" gap="tight" className="labeled-select-field" htmlFor={controlId}>
          <span>{label}</span>
          <div className="select-control-wrap">
            {trigger}
            {hasOptions ? <CaretDown aria-hidden="true" className="select__caret" size={13} /> : null}
          </div>
        </Grid>
      )}
      {label === undefined ? (
        <div className="select-control-wrap">
          {trigger}
          {hasOptions ? <CaretDown aria-hidden="true" className="select__caret" size={13} /> : null}
        </div>
      ) : null}
      {emptyReason}
      <AnchoredPopover matchAnchorWidth={matchAnchorWidth && !describedOptions} className={describedOptions ? "select-popover select-popover-described" : "select-popover select-popover-plain"} anchorRef={triggerRef} id={listboxId} onDismiss={closePopover} open={open} role="listbox">
        {isSearchable ? (
          <div className="select-search">
            <MagnifyingGlass aria-hidden="true" className="select-search__icon" size={14} />
            <input
              aria-controls={listboxId}
              aria-label={props.searchable === true ? props.searchLabel : undefined}
              autoComplete="off"
              className="field select-search__input"
              onChange={(event) => {
                setQuery(event.currentTarget.value);
                setActiveIndex(0);
              }}
              onKeyDown={handleNavigationKeyDown}
              ref={searchInputRef}
              role="combobox"
              type="text"
              value={query}
            />
          </div>
        ) : null}
        {visibleOptions.length === 0 && isSearchable ? (
          <div className="popover-empty" role="status">
            {props.searchable === true ? props.emptySearchMessage : null}
          </div>
        ) : (
          groupedRows.map((row) => (
            <div
              aria-label={row.group}
              key={row.group ?? `${row.rows[0]?.index ?? 0}`}
              role={row.group === undefined ? undefined : "group"}
            >
              {row.group === undefined ? null : (
                <div className="perdura-text-metadata perdura-text-regular select-option-group-label" role="presentation">
                  {row.group}
                </div>
              )}
              {row.rows.map(({ index, option }) => (
                <Button
                  variant="option"
                  aria-disabled={option.disabled === true}
                  aria-selected={option.value === value}
                  className="select-option"
                  // The option's own value, the way a native `<option>` carried
                  // it: an identity on the DOM that does not shift when copy does.
                  data-value={option.value}
                  disabled={option.disabled === true}
                  id={optionDomId(listboxId, index)}
                  key={option.value}
                  onClick={() => commit(option)}
                  onMouseDown={(event) => event.preventDefault()}
                  role="option"
                >
                  <span className="select-option__label" {...(describedOptions ? whenTruncated() : {})}>{option.label}</span>
                  {option.description === undefined ? null : (
                    <span className="select-option__description">{option.description}</span>
                  )}
                </Button>
              ))}
            </div>
          ))
        )}
      </AnchoredPopover>
    </div>
  );
}
