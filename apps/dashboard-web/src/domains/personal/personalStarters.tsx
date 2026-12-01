import { CurrencyBtc, FolderSimple, PaperPlaneTilt, Sun } from "@phosphor-icons/react";
import { t } from "@/infra/i18n/t";

/**
 * Each example shows the full request and fills the composer without sending.
 * The messaging example names the app a reader of the display language most
 * likely uses, so its catalog entry differs per language.
 */
export function personalStarters() {
  const starter = (key: "bitcoin" | "recurring" | "downloads" | "im", Icon: typeof Sun) =>
    ({ prompt: t(`personal.starterPrompts.${key}`), icon: <Icon size={18} /> });
  return [
    starter("bitcoin", CurrencyBtc),
    starter("recurring", Sun),
    starter("downloads", FolderSimple),
    starter("im", PaperPlaneTilt),
  ];
}
