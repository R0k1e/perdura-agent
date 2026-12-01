import type { ReactNode } from "react";
import { t } from "@/infra/i18n/t";
import { DisclosurePanel } from "./DisclosurePanel";

export function ListDisclosure({ count, children }: { count?: number; children: ReactNode }) {
  return <DisclosurePanel summary={count === undefined ? t("primitives.moreItemsWithoutCount") : t("primitives.moreItems", { count })}>{children}</DisclosurePanel>;
}
