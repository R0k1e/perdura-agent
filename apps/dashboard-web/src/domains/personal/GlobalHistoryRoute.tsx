import { Row, Text } from "@/primitives/StyleUtilities";
import { PageHead } from "@/shell/PageHead";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { ProductPage } from "@/shell/ProductPage";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { GlobalActivityRecords } from "./WorkActivityRecords";
import { defaultHistory } from "./activityNavigation";
import { ActivityPath, useReceiptsActivityLink } from "./ActivityPath";

export function GlobalHistoryRoute() {
  const focus = useWorkspaceStore((state) => state.contextFocus);
  const { openContext, openCenter } = useWorkspaceNavigation();
  const selection = { ...(focus?.kind === "history" ? focus : { ...defaultHistory, filter: "work" as const }), global: true };
  const receipts = useReceiptsActivityLink(selection.dates === null ? "all" : selection.dates);
  const daily = selection.filter === "work" && selection.presentation !== "full";
  const choose = (filter: "work" | "all") => {
    openCenter("history", "replace", { contextFocus: { kind: "history", ...selection, filter, presentation: undefined } });
  };
  return <ProductPage className="personal-global-activity">
    <ActivityPath receipts={receipts} />
    <PageHead title={t("personal.globalActivityTitle")} status={null}><Text as="p" role="prose" tone="secondary" className="personal-page-description">{t("personal.globalActivityDescription")}</Text></PageHead>
    <Row as="nav" gap="normal" className="personal-activity-nav" aria-label={t("personal.activityViews")}>
      <Button variant="tab" aria-current={daily ? "page" : undefined} onClick={() => choose("work")}>{t("personal.dailyActivity")}</Button>
      <Button variant="tab" aria-current={daily ? undefined : "page"} onClick={() => choose("all")}>{t("personal.completeRecords")}</Button>
    </Row>
    <GlobalActivityRecords groupByOwner={daily} selection={selection} onSelection={(next) => openCenter("history", "replace", { contextFocus: { kind: "history", ...next } })} onNavigate={openContext} />
  </ProductPage>;
}
