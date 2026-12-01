import { getLocale } from "@/infra/i18n/locale";

/** Text a plugin declares once for every reader, or per locale (PLUGIN-DISPLAY-TEXT-001). */
export type LocalizedText = string | Readonly<Record<string, string>>;

/** The reader's locale, else English, else the first language the text declares. */
export function localizedText(value: LocalizedText): string {
  if (typeof value === "string") {
    return value;
  }
  return value[getLocale()] ?? value.en ?? Object.values(value)[0] ?? "";
}
