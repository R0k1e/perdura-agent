import { Cluster } from "@/primitives/StyleUtilities";
import type { ContextFocus, ContextPage, ContextTarget, WorkHistorySelection } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { buildWorkspaceSearch } from "@/app/workspaceUrlState";
import { t } from "@/infra/i18n/t";
import { PageHeader } from "@/primitives/DashboardLayout";
import { Select } from "@/primitives/Select";
import { ProductPage } from "@/shell/ProductPage";
import { whenTruncated } from "@/primitives/tooltip";
import { useContextDetailQuery, useContextDirectoryQuery, viewWorkspaceTitle } from "./contextQueries";
import { defaultHistory } from "./activityNavigation";
import { ActivityPath, useReceiptsActivityLink } from "./ActivityPath";
import { GlobalActivityRecords, WorkActivityRecords } from "./WorkActivityRecords";
import { activityIdentity } from "./activityLine";
import { useReceipt } from "./useReceipt";

export function WorkHistoryRoute({ target, focus, onNavigate }: { target: ContextTarget; focus: ContextFocus | null; onNavigate: (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void }) {
  const selection = focus?.kind === "history" ? focus : defaultHistory;
  const openSelection = (next: WorkHistorySelection) => onNavigate(target, "records", { kind: "history", ...next });
  const { api } = useConnectionApi(target.connectionId);
  const { openContext } = useWorkspaceNavigation();
  const directory = useContextDirectoryQuery(api, target.connectionId);
  const workspace = directory.data?.items.find(item => item.layer === "workspace" && (item.context_id === target.contextId || item.descendant_context_ids?.includes(target.contextId)));
  const workspaceTarget = { ...target, contextId: workspace?.context_id ?? target.contextId };
  const context = useContextDetailQuery(api, workspaceTarget);
  const receipt = useReceipt(api, selection.workItemId === null ? null : { ...target, workItemId: selection.workItemId });
  const receipts = useReceiptsActivityLink();
  const workItemId = selection.workItemId;
  const parentFocus = workItemId === null ? null : { kind: "receipt" as const, workItemId };
  const parentTarget = parentFocus === null ? workspaceTarget : target;
  const owner = workspace ?? context.data;
  const parentTitle = parentFocus === null
    ? owner === undefined ? t("personal.navigation.work") : viewWorkspaceTitle(owner)
    : receipt.receipt?.workItem ?? t("personal.activityScopeItem");
  const parentHref = buildWorkspaceSearch({ center: "work", contextTarget: parentTarget, contextPage: "progress", contextFocus: parentFocus, searchQuery: "", settingsSection: null, pluginTarget: null });
  const recordFallback = receipt.receipt?.fullRecord.find(row => row.item !== undefined && activityIdentity(row.item) === selection.recordKey)?.item;
  const itemScope = selection.workItemId !== null || selection.eventId !== null;
  const scope = selection.global ? "all" : selection.workspace || !itemScope ? "workspace" : "item";
  const options = [
    ...(itemScope ? [{ value: "item" as const, label: t(selection.eventId === null ? "personal.activityScopeWork" : "personal.activityScopeEvent") }] : []),
    { value: "workspace" as const, label: t("personal.activityScopeWorkspace") },
    { value: "all" as const, label: t("personal.activityScopeAll") },
  ];
  const feedSelection = scope === "item" ? selection : { ...selection, workItemId: null, eventId: null, recordKey: undefined };
  const changeFilters = (next: WorkHistorySelection) => openSelection({ ...next, workItemId: selection.workItemId, eventId: selection.eventId });
  return <ProductPage className={scope === "all" ? "personal-global-activity" : "personal-context-activity"}>
    <ActivityPath receipts={receipts}><span aria-hidden="true">/</span><a className="receipt-link wa-text-truncate" {...whenTruncated()} href={parentHref} onClick={event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      openContext(parentTarget, "progress", parentFocus, true);
    }}>{parentTitle}</a></ActivityPath>
    <PageHeader title={t("personal.globalActivityTitle")} actions={<Cluster wrap="nowrap" className="activity-scope-control">
      <Select ariaLabel={t("personal.activityScopeLabel")} placeholder={t("personal.activityScopeLabel")} emptyOptionsMessage={t("personal.unavailable")} options={options} value={scope} onChange={value => openSelection({ ...selection, global: value === "all" || undefined, workspace: value === "workspace" || undefined })} />
    </Cluster>} />
    {scope === "all" || scope === "workspace" && (workspace?.descendant_context_ids?.length ?? 0) > 0
      ? <GlobalActivityRecords connection={target.connectionId} workspaceId={scope === "workspace" ? workspace?.context_id : undefined} selection={feedSelection} onSelection={changeFilters} onNavigate={onNavigate} />
      : <WorkActivityRecords recordFallback={scope === "item" ? recordFallback : undefined} target={workspace === undefined || scope === "item" ? target : workspaceTarget} onNavigate={onNavigate} selection={feedSelection} onSelection={changeFilters} />}
  </ProductPage>;
}
