import { Inline } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { Select } from "@/primitives/Select";
import type { SelectOption } from "@/primitives/Select";
import { TIMEZONE_OPTIONS } from "@/primitives/timezones";
import { t } from "@/infra/i18n/t";

// The scope-reset sentinel: the timezone control offers "clear this scope" as
// a real, selectable row rather than only as the trigger's placeholder text,
// matching the reset option the native `<select>` implementation always
// rendered first. `""` is safe as a sentinel because TIMEZONE_OPTIONS never
// contains an empty string.
const UNSET_OPTION_VALUE = "";

// One control per field kind, behind a uniform value/onChange boundary. The
// draft value arrives as `unknown` (the draft is a dynamic nested object) and is
// coerced here at the single dynamic boundary. Adding a field kind means adding
// one case; no section knows how a field is rendered.

type SettingsFieldKind =
  | "text"
  | "timezone"
  | "number"
  | "boolean"
  | "readonly"
  | "string-list"
  | "plugin-path-list";

type FieldControlProps = {
  ariaLabelledBy?: string;
  ariaDescribedBy?: string;
  kind: SettingsFieldKind;
  value: unknown;
  onChange: (next: unknown) => void;
  onCommit?: () => void;
  editable: boolean;
  // A control whose declared prerequisite is off: shown with its value, not editable.
  disabled?: boolean;
  // The field label, the accessible name of a control that stands without one.
  label?: string;
  placeholder?: string;
};

function asString(value: unknown): string {
  return typeof value === "string" ? value : value == null ? "" : String(value);
}

function asNumber(value: unknown): number {
  return typeof value === "number" ? value : Number(value ?? 0);
}

function asStringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

export function FieldControl({
  ariaLabelledBy,
  ariaDescribedBy,
  kind,
  value,
  onChange,
  onCommit,
  editable,
  disabled = false,
  label,
  placeholder,
}: FieldControlProps): ReactNode {
  const accessibleControl = { "aria-labelledby": ariaLabelledBy, "aria-describedby": ariaDescribedBy };
  const accessibleSelect = { ariaLabelledBy, ariaDescribedBy };
  if (!editable || kind === "readonly") {
    return <span className="field field--readonly">{asString(value) || "—"}</span>;
  }

  if (kind === "text") {
    return (
      <input
        aria-label={label}
        {...accessibleControl}
        className="field"
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        onBlur={onCommit}
        placeholder={placeholder}
        value={asString(value)}
      />
    );
  }

  // Every scoped number can be left unset at a scope, so there is one number
  // control and it is empty when this scope holds nothing. It was two, and the
  // one that could not be null coerced absence to 0 — a value, and a different
  // one from the value that applies.
  if (kind === "number") {
    return (
      <input
        aria-label={label}
        {...accessibleControl}
        className="field settings-number-field"
        disabled={disabled}
        onChange={(event) => onChange(event.target.value === "" ? null : Number(event.target.value))}
        onBlur={onCommit}
        placeholder={placeholder}
        type="number"
        value={value == null ? "" : asNumber(value)}
      />
    );
  }

  if (kind === "timezone") {
    const timezone = asString(value);
    const emptyOptionLabel = placeholder ?? t("primitives.scopedValue.unset");
    const options: readonly SelectOption<string>[] = [
      { label: emptyOptionLabel, value: UNSET_OPTION_VALUE },
      ...TIMEZONE_OPTIONS.map((option) => ({ label: option, value: option })),
    ];
    return (
      <Select
        disabled={disabled}
        {...accessibleSelect}
        ariaLabel={t("primitives.timezonePicker.searchLabel")}
        emptySearchMessage={t("primitives.timezonePicker.noMatches")}
        // TIMEZONE_OPTIONS plus the reset option is never empty.
        emptyOptionsMessage={emptyOptionLabel}
        onChange={(next) => onChange(next === UNSET_OPTION_VALUE ? null : next)}
        options={options}
        pinCurrentValue
        placeholder={emptyOptionLabel}
        searchLabel={t("primitives.timezonePicker.searchLabel")}
        searchable
        value={timezone.length === 0 ? UNSET_OPTION_VALUE : timezone}
      />
    );
  }

  if (kind === "boolean") {
    return (
      <Inline as="label" className="settings-switch">
        <input
          aria-label={label}
          {...accessibleControl}
          checked={value === true}
          disabled={disabled}
          onChange={(event) => onChange(event.target.checked)}
          role="switch"
          type="checkbox"
        />
        <span aria-hidden="true" />
      </Inline>
    );
  }

  // string-list / plugin-path-list: one entry per line; blank lines dropped.
  return (
    <textarea
      aria-label={label}
      {...accessibleControl}
      className="field"
      disabled={disabled}
      onChange={(event) =>
        onChange(event.target.value.split("\n").map((line) => line.trim()).filter(Boolean))
      }
      onBlur={onCommit}
      placeholder={placeholder}
      rows={3}
      value={asStringList(value).join("\n")}
    />
  );
}
