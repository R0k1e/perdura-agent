import { expect } from "vitest";
import { getLocale, Locale } from "@/infra/i18n/locale";
import { formatSpan } from "@/primitives/span";

/**
 * Assert that the text a person reads states `seconds` in the shared span
 * format of the current language: never as a zero duration, never with a
 * decimal second, and in Chinese never with an English unit beside a number.
 */
export function expectSharedSpan(shown: string, seconds: number): void {
  expect(shown).toContain(formatSpan(seconds));
  expect(shown).not.toMatch(/(?<![\d.])0[\s ]?(?:ms|s|秒|毫秒)(?![a-z])/u);
  expect(shown).not.toMatch(/\d[.,]\d+[\s ]?(?:ms|s|秒|毫秒)/u);
  if (getLocale() === Locale.ZH_CN) expect(shown).not.toMatch(/\d[\s ]?(?:ms|µs|[smhd])(?![a-z])/u);
}
