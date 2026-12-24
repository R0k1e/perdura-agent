import { Grid } from "@/primitives/StyleUtilities";
import { useRef, useState, type ReactNode } from "react";
import { NotePencil, PencilSimple } from "@phosphor-icons/react";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import type { DashboardContextDetailViewOutput, DashboardContextDirectoryItemViewOutput, DashboardContextSummaryViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { ApiClient } from "@/infra/platform/apiClient";
import { Button } from "@/primitives/Button";
import { WorkspaceActionMenu } from "./WorkspaceActionMenu";
import { PageHead } from "@/shell/PageHead";
import { ContextControls } from "./ContextControls";
import { ContextQueryView, PresentedFailureScope, SourceUnavailable, WorkPageLoading } from "./ContextQueryView";
import { useHeldRead } from "@/infra/query/heldRead";
import { viewWorkspaceTitle, useContextDetailQuery, useContextDirectoryQuery, useContextApplicationsQuery, useContextProgressQuery } from "./contextQueries";
import { failureScope } from "@/infra/platform/failurePresentation";
import { takesMessages } from "@/infra/platform/agentOpenness";
import { useHeaderAgentStatus } from "./useHeaderAgentStatus";
import { closedAgentStatus, presentedStatusTone } from "./AgentStatusLine";
import { RunningDuration } from "@/primitives/RunningDuration";
import { WorkMetadataDialog, WorkMetadataText } from "./WorkMetadataEditor";
import { useWorkReceiptPages } from "./useReceipt";
import { WorkFigures } from "./ReceiptView";
import { summaryTotals } from "./receiptModel";
import { WorkPageLayout, type WorkTab } from "./WorkPageLayout";

export function WorkContextLayoutRoute({ target, page, onNavigate, children }: {
  target: ContextTarget;
  page: ContextPage;
  onNavigate: (target: ContextTarget, page: WorkTab, focus?: ContextFocus | null) => void;
  children: ReactNode;
}) {
  const { api } = useConnectionApi(target.connectionId);
  const detailQuery = useContextDetailQuery(api, target);
  const held = useHeldRead(detailQuery);
  const directory = useContextDirectoryQuery(api, target.connectionId);
  const owner = directory.data?.items.find(entry => entry.context_id === target.contextId);
  const applications = useContextApplicationsQuery(api, target);
  const marks = { applications: applications.data?.items.some(item => item.unseen) ?? false };
  const labels = { progress: t("personal.views.progress"), applications: t("personal.views.applications"), files: t("personal.views.files"), triggers: t("personal.views.triggers"), settings: t("personal.views.settings") };
  const pageLabel = page === "conversation" || page === "records" ? labels.progress : labels[page];
  return <WorkPageLayout destination={page}
    head={api !== null && detailQuery.data !== undefined ? <PresentedFailureScope value={held.isError ? failureScope(held.error) : null}><WorkHead api={api} target={target} directory={directory.data?.items ?? []} context={detailQuery.data} unavailable={held.isError} stoppedReason={owner?.availability === "unavailable" ? owner.unavailable_reason ?? undefined : undefined} /></PresentedFailureScope> : <header className="personal-work-pending-head"><h2>{owner === undefined ? t("personal.navigation.work") : viewWorkspaceTitle(owner)}</h2></header>}
    labels={labels}
    marks={marks}
    navigationLabel={t("personal.navigation.workPages")} onNavigate={(destination) => onNavigate({ ...target, inferenceId: null }, destination)}
  >
    {api === null ? <SourceUnavailable /> : <ContextQueryView connectionId={target.connectionId} query={detailQuery} reportFailure={page === "progress"} unavailableContent={page === "progress" ? children : undefined} pendingContent={<WorkPageLoading title={pageLabel} />}>{() => children}</ContextQueryView>}
  </WorkPageLayout>;
}

function workspaceTotals(root: DashboardContextSummaryViewOutput, totals: readonly DashboardContextSummaryViewOutput[]): DashboardContextSummaryViewOutput {
  // A Context with nothing measured has an unknown cost but adds no spend.
  const measured = totals.filter(item => item.code_run_count > 0 || item.input_tokens > 0 || item.output_tokens > 0);
  const unknown = measured.length === 0 || measured.some(item => item.cost == null);
  // A part whose every call went unmeasured adds to the count, not to the cost.
  const costs = measured.filter(item => item.input_tokens > 0 || item.output_tokens > 0).map(item => item.measured_cost);
  const known = costs.length > 0 && costs.every(item => item?.total_cost != null);
  return {
    ...root,
    active_seconds: totals.reduce((seconds, item) => seconds + item.active_seconds, 0),
    code_run_count: totals.reduce((count, item) => count + item.code_run_count, 0),
    input_tokens: totals.reduce((count, item) => count + item.input_tokens, 0),
    output_tokens: totals.reduce((count, item) => count + item.output_tokens, 0),
    cost: unknown ? null : measured.reduce((cost, item) => cost + (item.cost ?? 0), 0),
    cost_basis: unknown ? "unknown" : measured.some(item => item.cost_basis === "subscription") ? "subscription"
      : measured.some(item => item.cost_basis === "estimated") ? "estimated" : "billed",
    unmeasured_call_count: totals.reduce((count, item) => count + (item.unmeasured_call_count ?? 0), 0),
    measured_cost: !known ? undefined : {
      total_cost: costs.reduce((cost, item) => cost + (item?.total_cost ?? 0), 0),
      cost_basis: costs.some(item => item?.cost_basis === "estimated") ? "estimated" : "price_table",
      includes_subscription: costs.some(item => item?.includes_subscription === true),
    },
  };
}

/** The workspace title, status and actions. */
function WorkHead({ api, target, context, directory, unavailable, stoppedReason }: { api: ApiClient; target: ContextTarget; context: DashboardContextDetailViewOutput; directory: readonly DashboardContextDirectoryItemViewOutput[]; unavailable: boolean; stoppedReason?: string }) {
  const progress = useContextProgressQuery(api, target);
  const receipts = useWorkReceiptPages(context.layer !== "personal" ? api : null, target, directory);
  const root = receipts[0]?.data?.totals;
  const pages = receipts.flatMap(read => read.data === undefined ? [] : [read.data]);
  const agentStatus = useHeaderAgentStatus(target, progress.data, context);
  const [editing, setEditing] = useState<"title" | "instructions" | null>(null);
  const open = context.lifecycle === "open";
  // The Personal Agent's instructions are its internal system instruction, not a description for the reader.
  const personal = context.layer === "personal";
  const title = viewWorkspaceTitle(context);
  const actionsAnchor = useRef<HTMLDivElement>(null);
  const menuTrigger = useRef<HTMLElement | null>(null);
  const openEditor = (field: "title" | "instructions", close: () => void) => {
    menuTrigger.current = actionsAnchor.current?.querySelector<HTMLElement>('[aria-haspopup="menu"]') ?? null;
    close();
    setEditing(field);
  };
  const status = unavailable || stoppedReason !== undefined ? { tone: "neutral" as const, word: t("personal.agentStatus.unavailable"), reason: stoppedReason }
    : context.lifecycle === "closed" ? { tone: "neutral" as const, word: closedAgentStatus(context).label }
    : progress.isError ? { tone: "neutral" as const, word: t("personal.agentStatus.unavailable") }
    : agentStatus === null ? null
    : {
      tone: presentedStatusTone(agentStatus.state),
      word: agentStatus.label,
      reason: agentStatus.state === "working" && agentStatus.startedAt !== null
        ? <RunningDuration startedAt={agentStatus.startedAt} observedAt={agentStatus.observedAt} receivedAt={progress.dataUpdatedAt} />
        : undefined,
    };
  return <div className="personal-work-head"><PageHead
    title={<WorkMetadataText field="title" heading text={title} />}
    status={status}
    actions={<div ref={actionsAnchor}><WorkspaceActionMenu target={target} title={title} lifecycle={context.lifecycle}
      before={close => takesMessages(context) && !personal && target.inferenceId === null ? <Grid columns="implicit" gap="tight" className="personal-work-action-list">
        <Button role="menuitem" variant="row" onClick={() => openEditor("title", close)}><PencilSimple size={16} aria-hidden="true" />{t("personal.renameWork")}</Button>
        <Button role="menuitem" variant="row" onClick={() => openEditor("instructions", close)}><NotePencil size={16} aria-hidden="true" />{t("personal.editInstructions")}</Button>
      </Grid> : null}
      after={close => open ? <ContextControls api={api} target={target} onAction={close} /> : null} /></div>}>
    {personal ? <div className="personal-progress-goal"><p>{t("personal.personalAgentDescription")}</p></div> : context.instructions.trim() === "" ? null : <div className="personal-progress-goal"><WorkMetadataText field="instructions" text={context.instructions} /></div>}
    {root !== undefined ? <WorkFigures layout="summary" totals={summaryTotals(workspaceTotals(root, pages.map(page => page.totals)))} /> : null}
  </PageHead>{editing === null ? null : <WorkMetadataDialog key={editing} api={api} target={target} document={context} field={editing} onClose={() => setEditing(null)} returnFocusRef={menuTrigger} />}</div>;
}
