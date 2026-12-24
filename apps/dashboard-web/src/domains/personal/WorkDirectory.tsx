import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";
import { FailureDetails } from "@/infra/platform/failurePresentation";
import { RunningDuration } from "@/primitives/RunningDuration";
import { isLiveRun } from "./pageStatus";
import { ProductPage } from "@/shell/ProductPage";
import { useState } from "react";
import { Briefcase, Info } from "@phosphor-icons/react";
import type { ContextTarget } from "@/app/contextTarget";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { Button } from "@/primitives/Button";
import { approvalTitle } from "@/infra/i18n/systemLabels";
import { t } from "@/infra/i18n/t";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { LayoutCard, StatStrip } from "@/primitives/DashboardLayout";
import { WorkspaceActionMenu } from "./WorkspaceActionMenu";
import { presentedDirectoryStatus } from "./AgentStatusLine";
import { useRecentItems } from "./useRecentItems";
import { whenTruncated } from "@/primitives/tooltip";

const directoryIdentity = (item: DashboardContextDirectoryItemViewOutput) => item.context_id;
const directoryActivity = (item: DashboardContextDirectoryItemViewOutput) => item.latest_activity_at ?? null;

export function WorkDirectory({ connectionId, items, observedAt, receivedAt, onOpen, personalContextId, onCreateWork }: {
  connectionId: string;
  observedAt: number;
  receivedAt: number;
  onCreateWork?: () => void;
  personalContextId: string | null;
  items: readonly DashboardContextDirectoryItemViewOutput[];
  onOpen: (target: ContextTarget) => void;
  api?: ApiClient | null;
}) {
  const [showArchived, setShowArchived] = useState(false);
  const workItems = useRecentItems(items, directoryIdentity, directoryActivity).filter((item) => item.context_id !== personalContextId);
  const archivedCount = workItems.filter((item) => item.lifecycle === "closed").length;
  const visibleItems = workItems.filter((item) => (item.lifecycle === "closed") === showArchived);

  return <ProductPage>
    <WorkDirectoryIntroduction showArchived={showArchived} archivedCount={archivedCount} onShowArchived={setShowArchived} onCreateWork={onCreateWork} />
    {workItems.length === 0 ? <SurfaceEmptyState icon={<Briefcase aria-hidden="true" size={24} />} title={t("personal.noWork")} body={t("personal.noWorkBody")} action={onCreateWork === undefined ? undefined : <Button variant="primary" onClick={onCreateWork}>{t("personal.createWork")}</Button>} /> : visibleItems.length === 0 ? <SurfaceEmptyState icon={<Briefcase aria-hidden="true" size={24} />} title={t(showArchived ? "personal.noArchivedWork" : "personal.allWorkArchived")} body={t(showArchived ? "personal.noArchivedWorkBody" : "personal.allWorkArchivedBody")} /> : <Grid columns="implicit" gap="loose" className="personal-work-directory">
      {visibleItems.map((item) => {
        const target = { connectionId, contextId: item.context_id, inferenceId: null };
        const archived = item.lifecycle === "closed";
        const available = item.availability === "available";
        const name = item.title ?? t("personal.unknownWorkSource");
        const lifecycleLabel = item.lifecycle === "open" ? t("personal.lifecycle.open")
          : item.lifecycle === "closing" ? t("personal.lifecycle.closing")
            : item.lifecycle === "closed" ? t("personal.lifecycle.closed")
              : null;
        return <LayoutCard key={item.context_id}
          recordId={item.context_id}
          title={name}
          description={available ? item.instructions : t("personal.unavailable")}
          preview={!available || item.contextual_preview == null ? null : <Text tone="normal" truncate className="personal-work-preview" {...whenTruncated()}><span className="personal-work-preview-kind">{t("message_id" in item.contextual_preview ? "personal.decisions" : "personal.views.results")}</span>{previewTitle(item.contextual_preview)}</Text>}
          statistics={!available ? <FailureDetails evidence={JSON.stringify({ context_id: item.context_id, reason: item.unavailable_reason }, null, 2)} /> : <StatStrip>{item.active_work_item_count != null && item.active_work_item_count > 0 ? <span>{t("personal.activeWorkCount", { count: item.active_work_item_count })}</span> : null}{item.result_head_count != null && item.result_head_count > 0 ? <span>{t("personal.resultCount", { count: item.result_head_count })}</span> : null}{item.pending_request_count != null && item.pending_request_count > 0 ? <span>{t("personal.pendingDecisionCount", { count: item.pending_request_count })}</span> : null}{item.failed_inference_count != null && item.failed_inference_count > 0 ? <span>{t("personal.exceptions")} · {item.failed_inference_count}</span> : null}</StatStrip>}
          activity={available && item.latest_inference != null && isLiveRun(item.latest_inference) ? <RunningDuration startedAt={item.latest_inference.started_at ?? item.latest_inference.admitted_at} observedAt={observedAt} receivedAt={receivedAt}>{(duration) => t(item.latest_inference?.started_at == null ? "personal.currentExecutionAdmissionElapsed" : "personal.currentExecutionElapsed", { duration })}</RunningDuration> : !available || item.latest_activity_at == null ? null : <Text as="time" role="metadata" className="personal-work-activity" dateTime={new Date(item.latest_activity_at * 1000).toISOString()}>{t("personal.lastCodeRunActivity", { time: formatAbsoluteInstant(item.latest_activity_at) })}</Text>}
          status={archived ? t("personal.archivedStatus") : available && item.lifecycle !== "open" ? lifecycleLabel : <span role="status">{available ? presentedDirectoryStatus(item).label : t("personal.agentStatus.unavailable")}</span>}
          onOpen={() => onOpen(target)} openLabel={t("personal.openWork")}
          actions={<WorkspaceActionMenu target={target} title={item.title} lifecycle={item.lifecycle ?? "unavailable"} />} />;
      })}
    </Grid>}
  </ProductPage>;
}

/** A pending decision is named like every other decision row; a result by its title. */
function previewTitle(preview: NonNullable<DashboardContextDirectoryItemViewOutput["contextual_preview"]>): string {
  return "message_id" in preview ? approvalTitle(preview.title, preview.permissions) : preview.title;
}

function WorkDirectoryIntroduction({ showArchived, archivedCount, onShowArchived, onCreateWork }: { showArchived: boolean; archivedCount: number; onShowArchived: (archived: boolean) => void; onCreateWork?: () => void }) {
  return <Cluster wrap="nowrap" justify="space-between" gap="loose" className="perdura-text-supporting personal-directory-introduction">
    <Row as="nav" gap="loose" className="personal-directory-filters" aria-label={t("personal.navigation.work")}>
      <Button variant="tab" aria-current={!showArchived ? "page" : undefined} onClick={() => onShowArchived(false)}>{t("personal.workFilter")}</Button>
      <Button variant="tab" aria-current={showArchived ? "page" : undefined} onClick={() => onShowArchived(true)}>{t("personal.archivedFilter")}{archivedCount === 0 ? null : ` · ${archivedCount}`}</Button>
    </Row>
    <details className="personal-directory-help"><summary aria-label={t("personal.directoryHelp")}><Info size={17} aria-hidden="true" /></summary><p>{t("personal.archiveExplanation")}</p></details>
    {onCreateWork === undefined ? null : <Button variant="primary" onClick={onCreateWork}>{t("personal.createWork")}</Button>}
  </Cluster>;
}
