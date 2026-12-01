import type { MouseEvent, ReactNode } from "react";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { buildWorkspaceSearch, type WorkspaceUrlSnapshot } from "@/app/workspaceUrlState";
import { t } from "@/infra/i18n/t";
import { Row } from "@/primitives/StyleUtilities";

export function useReceiptsActivityLink(receiptDates?: WorkspaceUrlSnapshot["receiptDates"]) {
  const { openCenter } = useWorkspaceNavigation();
  const href = buildWorkspaceSearch({ center: "receipts", contextTarget: null, contextPage: "progress", contextFocus: null, searchQuery: "", settingsSection: null, pluginTarget: null, receiptDates });
  return { href, onClick: (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    openCenter("receipts", "push", { receiptDates });
  } };
}

export function ActivityPath({ receipts, children }: { receipts: ReturnType<typeof useReceiptsActivityLink>; children?: ReactNode }) {
  return <Row as="nav" align="baseline" gap="tight" aria-label={t("personal.activityPath")} className="perdura-text-metadata personal-history-scope">
    <a className="receipt-link" {...receipts}>{t("personal.views.receipts")}</a>{children}
    <span aria-hidden="true">/</span><span aria-current="page">{t("personal.globalActivityTitle")}</span>
  </Row>;
}
