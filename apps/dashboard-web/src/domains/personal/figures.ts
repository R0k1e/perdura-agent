import { getLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { wholeFigure } from "@/primitives/span";

const TOKEN_UNITS = [["thousands", 1_000], ["millions", 1_000_000], ["billions", 1_000_000_000]] as const;

/**
 * A token count abbreviated the same way in every language: thousands,
 * millions and billions with at most one decimal, named by the reader's
 * language (2.9K, 2.9千), and never broken across lines.
 */
export function formatTokens(count: number): string {
  const number = new Intl.NumberFormat(getLocale(), { maximumFractionDigits: 1 });
  let shown: string | null = null;
  for (const [unit, size] of TOKEN_UNITS) {
    if (count < size) break;
    const scaled = Math.round((count / size) * 10) / 10;
    shown = wholeFigure(t(`personal.receipt.tokens.${unit}`, { count: number.format(scaled) }));
    if (scaled < 1_000) break;
  }
  return shown ?? number.format(count);
}

/** A count of how many times something happened, never broken across lines. */
export function formatTimes(count: number): string {
  return wholeFigure(t("personal.record.times", { count }));
}
