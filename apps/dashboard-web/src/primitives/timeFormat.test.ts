import { afterEach, describe, expect, it, vi } from "vitest";
import {
  civilDate,
  epochSecondsFromMillis,
  formatAbsoluteInstant,
  formatClockInstant,
  formatDateInstant,
  formatLifecycleParts,
  formatRelativeInstant,
  getPreferredTimeZone,
  instantSortKey,
  setPreferredTimeZone,
  shiftCivilDate,
  zonedMidnight,
} from "./timeFormat";
import {
  formatLifecycleTimestamp,
  formatRelativeTime,
  formatTime,
} from "@/domains/workbench/format";
import { formatTimestamp } from "@/domains/events/eventsFormat";
import { getLocale } from "@/infra/i18n/locale";

// Deterministic PRNG (mulberry32) so the property-style cases below are
// reproducible across runs without pulling in a fuzzing dependency this repo
// does not otherwise use — the codebase's only other "property" style is
// hand-generated case matrices (see `format.test.ts`'s `it.each`).
function mulberry32(seed: number): () => number {
  let state = seed;
  return () => {
    state |= 0;
    state = (state + 0x6d2b79f5) | 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const NOT_RECORDED_INSTANTS: ReadonlyArray<number | null | undefined> = [
  null,
  undefined,
  0,
  -1,
  -1_700_000_000,
  Number.NaN,
  Number.POSITIVE_INFINITY,
  Number.NEGATIVE_INFINITY,
];

// Roughly 2000-01-01T00:00:00Z .. 2049-12-31T00:00:00Z, well clear of the
// guard boundary at 0 and of the far future, so every sample is unambiguously
// "recorded".
function randomRecordedInstants(seed: number, count: number): number[] {
  const random = mulberry32(seed);
  const start = 946_684_800; // 2000-01-01T00:00:00Z
  const span = 1_577_836_800; // ~50 years, in seconds
  return Array.from({ length: count }, () => Math.floor(start + random() * span));
}

afterEach(() => {
  setPreferredTimeZone(null);
});

describe("guard: only a finite, positive instant is recorded", () => {
  it.each(NOT_RECORDED_INSTANTS)(
    "formatAbsoluteInstant(%p) falls back to the unrecorded placeholder",
    (value) => {
      expect(formatAbsoluteInstant(value)).toBe("not recorded");
    },
  );

  it.each(NOT_RECORDED_INSTANTS)("formatDateInstant(%p) falls back", (value) => {
    expect(formatDateInstant(value)).toBe("not recorded");
  });

  it.each(NOT_RECORDED_INSTANTS)("formatClockInstant(%p) falls back", (value) => {
    expect(formatClockInstant(value)).toBe("not recorded");
  });

  it.each(NOT_RECORDED_INSTANTS)("formatRelativeInstant(%p) falls back", (value) => {
    expect(formatRelativeInstant(value)).toBe("not recorded");
  });

  it.each(NOT_RECORDED_INSTANTS)("formatLifecycleParts(%p) is null", (value) => {
    expect(formatLifecycleParts(value)).toBeNull();
  });

  it.each(NOT_RECORDED_INSTANTS)("instantSortKey(%p) sorts to the very beginning", (value) => {
    expect(instantSortKey(value)).toBe(Number.NEGATIVE_INFINITY);
  });

  it("treats a recorded instant as everything the guard is not", () => {
    expect(formatAbsoluteInstant(1_700_000_000)).not.toBe("not recorded");
    expect(formatLifecycleParts(1_700_000_000)).not.toBeNull();
    expect(instantSortKey(1_700_000_000)).toBeGreaterThan(Number.NEGATIVE_INFINITY);
  });
});

describe("year: shown iff the instant's year differs from now's, in the resolved zone", () => {
  it("property holds across many generated instants and now-anchors", () => {
    setPreferredTimeZone("UTC");
    const random = mulberry32(7);
    const instants = randomRecordedInstants(1, 200);
    for (const epochSeconds of instants) {
      // A second independent "now" per instant, so the property is checked
      // against more than one fixed anchor.
      const nowSeconds = Math.floor(946_684_800 + random() * 1_577_836_800);
      const now = nowSeconds * 1000;
      const instantYear = new Date(epochSeconds * 1000).getUTCFullYear();
      const nowYear = new Date(now).getUTCFullYear();
      const shouldShowYear = instantYear !== nowYear;

      const absolute = formatAbsoluteInstant(epochSeconds, now);
      const date = formatDateInstant(epochSeconds, now);
      const yearText = String(instantYear);

      expect(absolute.includes(yearText)).toBe(shouldShowYear);
      expect(date.includes(yearText)).toBe(shouldShowYear);
    }
  });

  it("never shows a year for an instant in the current year", () => {
    setPreferredTimeZone("UTC");
    const now = Date.UTC(2026, 5, 15, 12, 0, 0);
    const sameYear = Date.UTC(2026, 0, 5, 14, 22, 0) / 1000;

    expect(formatAbsoluteInstant(sameYear, now)).not.toMatch(/2026/);
    expect(formatDateInstant(sameYear, now)).not.toMatch(/2026/);
  });

  it("always shows the year once it crosses a year boundary — report #56", () => {
    setPreferredTimeZone("UTC");
    // "A few days ago" read as "Jan 5" with no year, mistaken for this
    // January, when it was actually 13 months earlier.
    const now = Date.UTC(2026, 1, 1, 9, 0, 0);
    const lastYear = Date.UTC(2025, 0, 5, 14, 22, 0) / 1000;

    expect(formatAbsoluteInstant(lastYear, now)).toContain("2025");
    expect(formatDateInstant(lastYear, now)).toContain("2025");
  });

  it("clockLabel-shaped output never carries a year, whatever the gap", () => {
    setPreferredTimeZone("UTC");
    const decadeAgo = Date.UTC(2016, 0, 5, 14, 22, 0) / 1000;

    expect(formatClockInstant(decadeAgo)).not.toMatch(/20\d{2}/);
  });
});

describe("preferred time zone actually changes what renders", () => {
  it("the same instant renders a different clock and date across zones far enough apart", () => {
    // 2026-06-15T23:30:00Z: after midnight in Kiritimati (UTC+14, next
    // calendar day) and still the previous evening in Etc/GMT+12 (UTC-12).
    const epochSeconds = Date.UTC(2026, 5, 15, 23, 30, 0) / 1000;

    setPreferredTimeZone("Pacific/Kiritimati");
    const kiritimatiDate = formatDateInstant(epochSeconds);
    const kiritimatiClock = formatClockInstant(epochSeconds);

    setPreferredTimeZone("Etc/GMT+12");
    const gmtMinus12Date = formatDateInstant(epochSeconds);
    const gmtMinus12Clock = formatClockInstant(epochSeconds);

    expect(kiritimatiDate).not.toBe(gmtMinus12Date);
    expect(kiritimatiClock).not.toBe(gmtMinus12Clock);
  });

  it("an unset preference renders in the host zone, unchanged from before this module existed", () => {
    expect(getPreferredTimeZone()).toBeNull();
    const epochSeconds = 1_700_000_000;
    const hostRendered = new Date(epochSeconds * 1000).toLocaleTimeString("en-US", {
      hour: "2-digit",
      minute: "2-digit",
    });

    expect(formatClockInstant(epochSeconds)).toBe(hostRendered);
  });
});

describe("formatters: built once per shape, never once per rendered row", () => {
  it("renders the same text the platform's own locale formatting renders", () => {
    const now = Date.UTC(2026, 5, 15, 12, 0, 0);
    for (const zone of [null, "Pacific/Kiritimati", "Etc/GMT+12", "Asia/Shanghai"]) {
      setPreferredTimeZone(zone);
      const timeZone = zone ?? undefined;
      for (const epochSeconds of randomRecordedInstants(7, 60)) {
        const instant = new Date(epochSeconds * 1000);
        const year = (millis: number) =>
          new Date(millis).toLocaleDateString("en-US", { year: "numeric", timeZone });
        const showYear = year(instant.getTime()) !== year(now) ? "numeric" : undefined;
        expect(formatAbsoluteInstant(epochSeconds, now)).toBe(
          instant.toLocaleString(getLocale(), {
            year: showYear,
            month: "short",
            day: "numeric",
            hour: "2-digit",
            minute: "2-digit",
            timeZone,
          }),
        );
        expect(formatDateInstant(epochSeconds, now)).toBe(
          instant.toLocaleDateString(getLocale(), {
            year: showYear,
            month: "short",
            day: "numeric",
            timeZone,
          }),
        );
        expect(formatClockInstant(epochSeconds, { withSeconds: true })).toBe(
          instant.toLocaleTimeString(getLocale(), {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
            timeZone,
          }),
        );
      }
    }
  });

  it("constructs no formatter for the thousandth row of a shape it has already rendered", () => {
    const instants = randomRecordedInstants(11, 1000);
    const now = Date.UTC(2026, 5, 15, 12, 0, 0);
    formatAbsoluteInstant(instants[0], now);
    formatRelativeInstant(instants[0], now);
    const constructedDateTime = vi.spyOn(Intl, "DateTimeFormat");
    const constructedRelative = vi.spyOn(Intl, "RelativeTimeFormat");
    try {
      for (const epochSeconds of instants) {
        formatAbsoluteInstant(epochSeconds, now);
        formatRelativeInstant(epochSeconds, now);
      }
      expect(constructedDateTime).not.toHaveBeenCalled();
      expect(constructedRelative).not.toHaveBeenCalled();
    } finally {
      constructedDateTime.mockRestore();
      constructedRelative.mockRestore();
    }
  });
});

describe("DST: Intl resolves the transition, nothing here reimplements offset arithmetic", () => {
  it("renders the spring-forward gap as a wall-clock jump, not a 2-minute one", () => {
    setPreferredTimeZone("America/New_York");
    // 2024-03-10 07:00 UTC is the U.S. spring-forward instant: 01:59:00 EST
    // becomes 03:00:00 EDT one UTC-second later.
    const beforeTransition = Date.UTC(2024, 2, 10, 6, 59, 0) / 1000;
    const afterTransition = Date.UTC(2024, 2, 10, 7, 1, 0) / 1000;

    expect(formatClockInstant(beforeTransition)).toContain("01:59");
    expect(formatClockInstant(afterTransition)).toContain("03:01");
  });
});

describe("display-zone civil days", () => {
  it("uses the selected zone for a known instant and keeps the host zone out of it", () => {
    const instant = Date.UTC(2026, 10, 1, 11, 0, 0) / 1000;
    expect(civilDate(instant, "Pacific/Auckland")).toBe("2026-11-02");
    expect(civilDate(instant, "UTC")).toBe("2026-11-01");
    expect(zonedMidnight("2026-11-02", "Pacific/Auckland")).toBe(instant);
  });

  it("ends a through-day at the next civil midnight, including spring and fall", () => {
    const spring = zonedMidnight("2026-03-09", "America/New_York") - zonedMidnight("2026-03-08", "America/New_York");
    const fall = zonedMidnight("2026-11-02", "America/New_York") - zonedMidnight("2026-11-01", "America/New_York");
    const shanghai = zonedMidnight("2026-03-09", "Asia/Shanghai") - zonedMidnight("2026-03-08", "Asia/Shanghai");
    expect(spring).toBe(23 * 60 * 60);
    expect(fall).toBe(25 * 60 * 60);
    expect(shanghai).toBe(24 * 60 * 60);
    expect(shiftCivilDate("2026-03-08", 1)).toBe("2026-03-09");
    expect(zonedMidnight(shiftCivilDate("2026-11-01", 1), "America/New_York") - zonedMidnight("2026-11-01", "America/New_York")).toBe(fall);
  });
});

describe("civil-day boundaries at midnight transitions", () => {
  it("includes the first occurrence when midnight repeats", () => {
    expect(zonedMidnight("2026-11-01", "America/Havana")).toBe(Date.UTC(2026, 10, 1, 4) / 1000);
    expect(zonedMidnight("2026-11-02", "America/Havana") - zonedMidnight("2026-11-01", "America/Havana")).toBe(25 * 3600);
  });

  it("starts at the first existing instant when midnight is skipped", () => {
    expect(zonedMidnight("2026-09-06", "America/Santiago")).toBe(Date.UTC(2026, 8, 6, 4) / 1000);
    expect(zonedMidnight("2026-09-07", "America/Santiago") - zonedMidnight("2026-09-06", "America/Santiago")).toBe(23 * 3600);
  });
});

describe("determinism: the same input in the same state always renders the same text", () => {
  it("holds across many generated instants", () => {
    setPreferredTimeZone("Asia/Shanghai");
    for (const epochSeconds of randomRecordedInstants(42, 100)) {
      expect(formatAbsoluteInstant(epochSeconds)).toBe(formatAbsoluteInstant(epochSeconds));
      expect(formatDateInstant(epochSeconds)).toBe(formatDateInstant(epochSeconds));
      expect(formatClockInstant(epochSeconds)).toBe(formatClockInstant(epochSeconds));
    }
  });
});

describe("instantSortKey: chronological order, unrecorded instants first", () => {
  it("orders a shuffled mix of recorded and unrecorded instants correctly", () => {
    const recorded = randomRecordedInstants(99, 30);
    const mixed: Array<number | null> = [...recorded, null, null, 0, -5];
    const sorted = [...mixed].sort((left, right) => instantSortKey(left) - instantSortKey(right));

    const firstRecordedIndex = sorted.findIndex(
      (value) => value !== null && value !== 0 && value !== -5,
    );
    // Every unrecorded value (null, 0, a negative) sorts before every
    // recorded one.
    expect(sorted.slice(0, firstRecordedIndex).every((value) => value === null || value! <= 0)).toBe(
      true,
    );
    const recordedTail = sorted.slice(firstRecordedIndex) as number[];
    expect(recordedTail).toEqual([...recordedTail].sort((left, right) => left - right));
  });
});

describe("epochSecondsFromMillis: the one client-origin-millisecond boundary", () => {
  it("divides by exactly one thousand", () => {
    expect(epochSecondsFromMillis(1_700_000_000_000)).toBe(1_700_000_000);
    expect(epochSecondsFromMillis(0)).toBe(0);
  });

  it("round-trips through formatAbsoluteInstant like a native millisecond Date would", () => {
    const millis = 1_700_000_123_000;
    const viaSharedFormatter = formatAbsoluteInstant(epochSecondsFromMillis(millis));
    const viaNativeDate = new Date(millis).toLocaleString(getLocale(), {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });

    // Compared loosely (both derive from the same millisecond instant and
    // the same locale-default rendering path) rather than by exact string
    // equality, since `formatAbsoluteInstant` additionally applies the
    // year-crossing rule this Date call does not.
    expect(viaSharedFormatter.slice(0, 6)).toBe(viaNativeDate.slice(0, 6));
  });
});

describe("single authority: domains/workbench/format and domains/events/eventsFormat re-export the same functions", () => {
  it("formatTime is formatAbsoluteInstant, not a second implementation", () => {
    expect(formatTime).toBe(formatAbsoluteInstant);
  });

  it("formatRelativeTime is formatRelativeInstant", () => {
    expect(formatRelativeTime).toBe(formatRelativeInstant);
  });

  it("formatLifecycleTimestamp is formatLifecycleParts", () => {
    expect(formatLifecycleTimestamp).toBe(formatLifecycleParts);
  });

  it("eventsFormat's formatTimestamp is formatAbsoluteInstant", () => {
    expect(formatTimestamp).toBe(formatAbsoluteInstant);
  });
});
