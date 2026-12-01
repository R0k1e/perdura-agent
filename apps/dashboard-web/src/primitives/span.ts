import { t } from "@/infra/i18n/t";

/** Joins the words of one figure so a line never breaks inside it. */
const GLUE = "\u00a0";

/** A figure's words, glued so the figure never breaks across lines. */
export function wholeFigure(text: string): string {
  return text.replaceAll(" ", GLUE);
}

const SPAN_UNITS = [["days", 86_400], ["hours", 3_600], ["minutes", 60], ["seconds", 1]] as const;

/**
 * The one reading of a duration a person reads: the two largest nonzero units
 * in whole numbers, with minute precision for longer spans, in the reader's
 * language and never broken across lines. Something that took less than a
 * second reads as under a second, never as zero.
 */
export function formatSpan(seconds: number): string {
  if (seconds < 1) return wholeFigure(t("primitives.span.underSecond"));
  let rest = Math.round(seconds);
  const includeSeconds = rest < 3_600;
  const parts: string[] = [];
  for (const [unit, size] of SPAN_UNITS) {
    if (unit === "seconds" && !includeSeconds) break;
    const count = Math.floor(rest / size);
    rest -= count * size;
    if (count > 0) parts.push(wholeFigure(t(`primitives.span.${unit}`, { count })));
    if (parts.length === 2) break;
  }
  return parts.join(GLUE);
}

/**
 * A summed time that may hold nothing, such as a period's active time: an
 * empty sum reads as zero, and any counted time reads as {@link formatSpan}.
 */
export function formatSpanTotal(seconds: number): string {
  return seconds <= 0 ? wholeFigure(t("primitives.span.seconds", { count: 0 })) : formatSpan(seconds);
}
