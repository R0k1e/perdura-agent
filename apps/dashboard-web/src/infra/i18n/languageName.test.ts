import { afterEach, expect, it } from "vitest";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { languageName } from "@/infra/i18n/languageName";

afterEach(() => setLocale(Locale.EN));

it("names every language in its own language whichever display language is active", () => {
  const names = (locale: Locale) => {
    setLocale(locale);
    return Object.values(Locale).map((language) => languageName(language));
  };
  const english = names(Locale.EN);
  expect(names(Locale.ZH_CN)).toEqual(english);
  expect(new Set(english).size).toBe(english.length);
});

it("states Simplified Chinese in Chinese and English in English", () => {
  setLocale(Locale.ZH_CN);
  expect(languageName(Locale.ZH_CN)).toMatch(/\p{Script=Han}/u);
  expect(languageName(Locale.EN)).not.toMatch(/\p{Script=Han}/u);
});
