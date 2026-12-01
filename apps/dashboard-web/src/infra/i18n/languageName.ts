import { Locale } from "@/infra/i18n/locale";

// A language is named in its own language wherever it is listed, so a reader
// who cannot read the current display language can still find theirs. Two
// surfaces ask: the Dashboard's own display language and the language the Agent
// addresses the operator in. They name the same set, so they name it from here.
const LANGUAGE_NAMES: Readonly<Record<Locale, string>> = {
  [Locale.EN]: "English",
  [Locale.ZH_CN]: "简体中文",
};

export function languageName(locale: Locale): string {
  return LANGUAGE_NAMES[locale];
}
