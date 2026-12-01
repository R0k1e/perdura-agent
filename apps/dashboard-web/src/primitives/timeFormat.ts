import { t } from "@/infra/i18n/t";
import { getLocale } from "@/infra/i18n/locale";

/**
 * The single authority for turning a recorded instant into display text.
 * Every surface that used to format a timestamp itself — the workbench
 * inspectors, the events timeline and axis, the chat transcript — now calls
 * through here, so a guard fixed once is fixed everywhere, and a year shown
 * once is shown everywhere.
 */

// --- Preferred time zone -------------------------------------------------

/**
 * The IANA zone every rendered instant is expressed in, sourced from the
 * operator's `profile.user_timezone` scoped setting (see
 * `primitives/timezones.ts` for the picker and `domains/settings` for where
 * the value is edited). `null` means unset: the host runtime's own zone
 * applies, exactly as every `Intl` call already behaves when `timeZone` is
 * omitted — so a reader who never opens Settings sees exactly what they saw
 * before this module existed.
 */
let preferredTimeZone: string | null = null;

export function getPreferredTimeZone(): string | null {
  return preferredTimeZone;
}

/**
 * Feed the resolved `profile.user_timezone` value in from wherever it is
 * read, and every formatter below picks it up on its next call.
 * `app/PreferredTimeZoneSync` is that reader.
 */
export function setPreferredTimeZone(next: string | null): void {
  preferredTimeZone = next;
}

/** A calendar date in the selected display zone, as `YYYY-MM-DD`. */
export function civilDate(atSeconds: number, timeZone: string | null = getPreferredTimeZone()): string {
  const parts = dateTimeFormat("en-US", {
    timeZone: timeZone ?? undefined,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(new Date(atSeconds * 1000));
  const value = (type: Intl.DateTimeFormatPartTypes) => parts.find(part => part.type === type)?.value ?? "";
  return `${value("year").padStart(4, "0")}-${value("month")}-${value("day")}`;
}

/** Move a calendar date by whole days. The date itself does not depend on a zone's offset. */
export function shiftCivilDate(isoDate: string, days: number): string {
  const [year, month, day] = isoDate.split("-").map(Number);
  const date = new Date(0);
  date.setUTCFullYear(year ?? 0, (month ?? 1) - 1, (day ?? 1) + days);
  return date.toISOString().slice(0, 10);
}

/**
 * First instant of a civil day in the display zone. Searching calendar dates
 * also handles zones whose offset changes at midnight, where 00:00 can be
 * missing or occur twice. The next day's start remains the exclusive end.
 */
export function zonedMidnight(isoDate: string, timeZone: string | null = getPreferredTimeZone()): number {
  const [year, month, day] = isoDate.split("-").map(Number);
  const date = new Date(0);
  date.setUTCFullYear(year ?? 0, (month ?? 1) - 1, day ?? 1);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(isoDate) || date.toISOString().slice(0, 10) !== isoDate) {
    throw new RangeError("A civil date must be a valid YYYY-MM-DD date");
  }
  const nominal = date.getTime() / 1000;
  let before = nominal - 36 * 60 * 60;
  let after = nominal + 36 * 60 * 60;
  while (after - before > 1) {
    const middle = Math.floor((before + after) / 2);
    if (civilDate(middle, timeZone) < isoDate) before = middle;
    else after = middle;
  }
  return after;
}

/** `undefined` (not `null`) is what every `Intl` entry point below reads as
 * "use the host's own zone" — matching how `timeZone` behaves when the
 * option is omitted entirely. */
function timeZoneOption(): string | undefined {
  return preferredTimeZone ?? undefined;
}

// --- Formatter cache --------------------------------------------------------

// Building an `Intl` formatter costs far more than using one, and every row of
// a long conversation or timeline formats its instant on each render. One
// formatter per locale and option set serves every call that asks for that
// shape; the set of shapes is small and fixed by the functions below.
const dateTimeFormats = new Map<string, Intl.DateTimeFormat>();
const relativeTimeFormats = new Map<string, Intl.RelativeTimeFormat>();

function dateTimeFormat(
  locale: string,
  options: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormat {
  const key = `${locale}\u0000${JSON.stringify(options)}`;
  let formatter = dateTimeFormats.get(key);
  if (formatter === undefined) {
    formatter = new Intl.DateTimeFormat(locale, options);
    dateTimeFormats.set(key, formatter);
  }
  return formatter;
}

function relativeTimeFormat(locale: string): Intl.RelativeTimeFormat {
  let formatter = relativeTimeFormats.get(locale);
  if (formatter === undefined) {
    formatter = new Intl.RelativeTimeFormat(locale, { numeric: "auto" });
    relativeTimeFormats.set(locale, formatter);
  }
  return formatter;
}

// --- Guard ----------------------------------------------------------------

/**
 * Backend timestamps are always epoch seconds; there is no second numeric
 * convention here to guess between. A client-origin instant measured in
 * milliseconds (`Date.now()`, React Query's `dataUpdatedAt`) must convert
 * through `epochSecondsFromMillis` before it reaches any formatter in this
 * module — the boundary is explicit rather than inferred from magnitude.
 *
 * A value is "recorded" when it is a finite, positive instant. `0`,
 * negative values, and non-finite values are exactly as unrecorded as
 * `null`/`undefined`: every one of them fails to name a moment in time.
 */
function isRecordedInstant(
  epochSeconds: number | null | undefined,
): epochSeconds is number {
  return typeof epochSeconds === "number" && Number.isFinite(epochSeconds) && epochSeconds > 0;
}

/** The one place a client-origin millisecond instant becomes this module's
 * canonical epoch-seconds shape. */
export function epochSecondsFromMillis(millis: number): number {
  return millis / 1000;
}

// --- Absolute rendering -----------------------------------------------------

/**
 * The Gregorian year `epochMillis` falls on inside `timeZone`, as a plain
 * integer. Fixed to `en-US` for this internal comparison only — display
 * formatting elsewhere still honours the caller's own locale; only the
 * digits matter here, and every locale names the same Gregorian year for the
 * same instant in the same zone.
 */
function yearInZone(epochMillis: number, timeZone: string | undefined): number {
  return Number(dateTimeFormat("en-US", { year: "numeric", timeZone }).format(epochMillis));
}

/**
 * Whether `epochMillis` needs its year stated alongside `now`, in whichever
 * zone the reader is looking through. A timestamp from a different year
 * reads as this year's date if the year is left off — the defect behind
 * report #56 — so the two are compared in the same zone the instant itself
 * renders in, not the zone the code happens to run in.
 */
function crossesYear(epochMillis: number, now: number, timeZone: string | undefined): boolean {
  return yearInZone(epochMillis, timeZone) !== yearInZone(now, timeZone);
}

/**
 * "Jan 5, 14:22" for a same-year instant, "Jan 5, 2024, 14:22" once the year
 * differs from `now`'s. The general-purpose absolute label: the workbench
 * inspectors' `formatTime`, the events timeline's `formatTimestamp`, and the
 * chat transcript's per-message time all resolve to this.
 */
export function formatAbsoluteInstant(
  epochSeconds: number | null | undefined,
  now: number = Date.now(),
): string {
  if (!isRecordedInstant(epochSeconds)) {
    return t("primitives.timeFormat.unrecorded");
  }
  const timeZone = timeZoneOption();
  const instantMillis = epochSeconds * 1000;
  const showYear = crossesYear(instantMillis, now, timeZone);
  return dateTimeFormat(getLocale(), {
    year: showYear ? "numeric" : undefined,
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    timeZone,
  }).format(instantMillis);
}

/**
 * "Jan 5" for a same-year instant, "Jan 5, 2024" once the year differs from
 * `now`'s. Used where only the day matters — the events density axis' day
 * window label, and the `date` half of `formatLifecycleParts`.
 */
export function formatDateInstant(
  epochSeconds: number | null | undefined,
  now: number = Date.now(),
): string {
  if (!isRecordedInstant(epochSeconds)) {
    return t("primitives.timeFormat.unrecorded");
  }
  const timeZone = timeZoneOption();
  const instantMillis = epochSeconds * 1000;
  const showYear = crossesYear(instantMillis, now, timeZone);
  return dateTimeFormat(getLocale(), {
    year: showYear ? "numeric" : undefined,
    month: "short",
    day: "numeric",
    timeZone,
  }).format(instantMillis);
}

/**
 * "14:22", nothing else. Used only where the surrounding UI already states
 * the day — axis tick labels and a focused span's start/end inside a window
 * that is itself bounded to a single day or hour.
 *
 * `withSeconds` is for surfaces that read a clock rather than a schedule:
 * diagnostics compare observations seconds apart. `unrecorded` lets a dense
 * table substitute a narrower mark; what counts as unrecorded stays here.
 */
export function formatClockInstant(
  epochSeconds: number | null | undefined,
  options?: Readonly<{ withSeconds?: boolean; unrecorded?: string }>,
): string {
  if (!isRecordedInstant(epochSeconds)) {
    return options?.unrecorded ?? t("primitives.timeFormat.unrecorded");
  }
  return dateTimeFormat(getLocale(), {
    hour: "2-digit",
    minute: "2-digit",
    ...(options?.withSeconds === true ? { second: "2-digit" as const } : {}),
    timeZone: timeZoneOption(),
  }).format(epochSeconds * 1000);
}

// --- Relative rendering ------------------------------------------------------

// Largest first: the coarsest unit that still has a whole number of itself is
// the one a reader wants. `Intl.RelativeTimeFormat` names each unit, so
// nothing here spells "min" or "h" — the locale does. Elapsed time is zone-
// agnostic (a subtraction of two instants), so no `timeZone` option applies.
const RELATIVE_UNITS: ReadonlyArray<readonly [Intl.RelativeTimeFormatUnit, number]> = [
  ["day", 86_400_000],
  ["hour", 3_600_000],
  ["minute", 60_000],
  ["second", 1_000],
];

/**
 * How long ago something happened — "3 min ago" against "6 d ago" — as
 * opposed to `formatAbsoluteInstant`'s *when*.
 */
export function formatRelativeInstant(
  epochSeconds: number | null | undefined,
  now: number = Date.now(),
): string {
  if (!isRecordedInstant(epochSeconds)) {
    return t("primitives.timeFormat.unrecorded");
  }
  const elapsed = now - epochSeconds * 1000;
  const formatter = relativeTimeFormat(getLocale());
  for (const [unit, span] of RELATIVE_UNITS) {
    const magnitude = Math.trunc(elapsed / span);
    if (magnitude !== 0) {
      return formatter.format(-magnitude, unit);
    }
  }
  // Under a second, and a moment in the future — a clock skew of a few
  // hundred milliseconds — both read as now rather than as a negative age.
  return formatter.format(0, "second");
}

// --- Lifecycle triple ---------------------------------------------------

export type LifecycleTimestampParts = Readonly<{
  date: string;
  dateTime: string;
  time: string;
}>;

/**
 * A recorded lifecycle timestamp split into the three shapes a Step's
 * admitted/settled line needs: the calendar date (year-aware, sharable
 * across two timestamps that fall on the same day), the machine-readable
 * `<time dateTime>` value (always UTC-normalized ISO text — the zone
 * preference governs what a reader *sees*, never the wire-format instant a
 * browser or crawler parses), and the clock time alone.
 */
export function formatLifecycleParts(
  epochSeconds: number | null | undefined,
  now: number = Date.now(),
): LifecycleTimestampParts | null {
  if (!isRecordedInstant(epochSeconds)) {
    return null;
  }
  const timeZone = timeZoneOption();
  const instant = new Date(epochSeconds * 1000);
  return {
    date: formatDateInstant(epochSeconds, now),
    dateTime: instant.toISOString(),
    time: dateTimeFormat(getLocale(), {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
      timeZone,
    }).format(instant),
  };
}

// --- Sorting --------------------------------------------------------------

/**
 * A numeric key that orders recorded instants chronologically and sorts
 * every unrecorded instant to the very beginning, so a list ordered by this
 * key never needs to ask "recorded or not" twice.
 */
export function instantSortKey(epochSeconds: number | null | undefined): number {
  if (!isRecordedInstant(epochSeconds)) {
    return Number.NEGATIVE_INFINITY;
  }
  return epochSeconds * 1000;
}
