export enum Locale {
  EN = "en",
  ZH_CN = "zh-CN",
}

export const LOCALE_STORAGE_KEY = "perdura.dashboard.locale.v1";

const listeners = new Set<() => void>();

export const LOCALES: readonly Locale[] = [Locale.EN, Locale.ZH_CN];

/**
 * The language a tag names, or `null` when this build speaks no such language.
 * A tag arrives as a stored preference, a browser language, or a scoped
 * setting's value; all three are strings until they pass through here.
 */
export function localeFromTag(tag: string | null): Locale | null {
  return LOCALES.find((locale) => locale === tag) ?? null;
}

export function resolveLocale(
  persistedLocale: string | null,
  preferredLanguages: readonly string[],
): Locale {
  const persisted = localeFromTag(persistedLocale);
  if (persisted !== null) {
    return persisted;
  }
  if (preferredLanguages.some((language) => language.toLowerCase().startsWith("zh"))) {
    return Locale.ZH_CN;
  }
  return Locale.EN;
}

function initialLocale(): Locale {
  if (typeof window === "undefined") {
    return Locale.EN;
  }
  return resolveLocale(
    window.localStorage.getItem(LOCALE_STORAGE_KEY),
    window.navigator.languages,
  );
}

let activeLocale = initialLocale();

export function getLocale(): Locale {
  return activeLocale;
}

export function setLocale(nextLocale: Locale): void {
  if (activeLocale === nextLocale) {
    return;
  }
  activeLocale = nextLocale;
  if (typeof window !== "undefined") {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, nextLocale);
    window.document.documentElement.lang = nextLocale;
  }
  for (const listener of listeners) {
    listener();
  }
}

export function synchronizeDocumentLocale(): void {
  if (typeof document !== "undefined") {
    document.documentElement.lang = activeLocale;
  }
}

export function subscribeLocale(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
