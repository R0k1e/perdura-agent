import type { ConfigValueSource } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n";

export type ScopedValuePresentation = Readonly<{
  inherited: boolean;
  text: string;
}>;

type ScopedValueFormatter = (value: unknown) => string | null;

const SOURCE_MARKER_KEYS: Readonly<Record<ConfigValueSource, TranslationKey>> = {
  builtin: "primitives.scopedValue.default",
  instance: "primitives.scopedValue.inherited",
  context: "primitives.scopedValue.inherited",
};

export function presentScopedValue({
  effectiveValue,
  formatValue = formatPrimitiveScopedValue,
  inheritedFrom,
  localValue,
}: {
  effectiveValue: unknown;
  formatValue?: ScopedValueFormatter;
  inheritedFrom: ConfigValueSource;
  localValue: unknown;
}): ScopedValuePresentation {
  const inherited = localValue === null || localValue === undefined;
  const selectedValue = inherited ? effectiveValue : localValue;
  const formattedValue =
    formatValue(selectedValue) ?? t("primitives.scopedValue.unset");
  return {
    inherited,
    text: inherited
      ? t(SOURCE_MARKER_KEYS[inheritedFrom], { value: formattedValue })
      : formattedValue,
  };
}

function formatPrimitiveScopedValue(value: unknown): string | null {
  if (typeof value === "string") {
    return value.length === 0 ? null : value;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  return null;
}
