import { t } from "@/infra/i18n";

const KIBIBYTE = 1024;
const MEBIBYTE = KIBIBYTE * 1024;
const GIBIBYTE = MEBIBYTE * 1024;

// Single authority for human-readable byte counts. Files, chat attachments,
// runtime stats, and the Plugin package listing all display the same quantity,
// so they render it the same way and translate it in one place.
//
// Bytes stay whole — "1.5 B" is noise. Every larger unit keeps one decimal,
// which is the smallest step that still distinguishes 1.2 MB from 1.9 MB.
export function formatByteSize(bytes: number): string {
  if (bytes < KIBIBYTE) {
    return t("primitives.byteSize.bytes", { value: String(Math.round(bytes)) });
  }
  if (bytes < MEBIBYTE) {
    return t("primitives.byteSize.kilobytes", { value: (bytes / KIBIBYTE).toFixed(1) });
  }
  if (bytes < GIBIBYTE) {
    return t("primitives.byteSize.megabytes", { value: (bytes / MEBIBYTE).toFixed(1) });
  }
  return t("primitives.byteSize.gigabytes", { value: (bytes / GIBIBYTE).toFixed(1) });
}
