import { t } from "@/infra/i18n/t";

/** The product initial inside its host avatar. */
export function ProductMark() {
  return <span aria-hidden="true" data-brand-mark="">{t("personal.personalAgent").charAt(0)}</span>;
}
