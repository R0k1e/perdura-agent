import { useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { dashboardContextMetadataPatch } from "@/generated/ui/client";
import type { DashboardContextDetailViewOutput, DashboardContextDirectoryItemViewOutput, DashboardContextProgressViewOutput, DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { ApiClient } from "@/infra/platform/apiClient";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";
import { Cluster, Grid, Inline } from "@/primitives/StyleUtilities";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { StatusDot } from "@/primitives/StatusDot";
import { TextField } from "@/primitives/TextField";
import { ProductSection } from "@/shell/ProductPage";
import { ContextNamespace } from "@/domains/workbench/ContextNamespace";
import { AvailabilityNotice, type FailedRead } from "./ContextQueryView";
import { useContextDetailQuery, useContextResultsQuery, useContextStateQuery } from "./contextQueries";
import { runsNewestFirst } from "./pageStatus";
import { FailedRunActions } from "./runFailure";
import { PendingDecision } from "./PendingDecision";
import { PendingDecisionPager } from "./PendingDecisionPager";
import { listEntries, receiptEntries, WorkList } from "./ReceiptDirectory";
import { CaretRight } from "@phosphor-icons/react";
import { activityLink, defaultHistory } from "./activityNavigation";
import { useWorkReceiptPages } from "./useReceipt";
import { useHeldReads } from "@/infra/query/heldRead";

type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;

/** A workspace with no job yet: its description starts one through the instructions edit that wakes its Agent. */
function OverviewStart({ api, target, context }: { api: ApiClient; target: ContextTarget; context: DashboardContextDetailViewOutput }) {
  const client = useQueryClient();
  const [instructions, setInstructions] = useState("");
  const intent = useRef<ReturnType<typeof createMutationIntent<{ expected_revision: number; instructions: string }>> | null>(null);
  const start = useMutation({ mutationFn: async (request: { expected_revision: number; instructions: string }) => {
    const current = intent.current?.instructions === request.instructions ? intent.current : createMutationIntent(request);
    intent.current = current;
    await dashboardContextMetadataPatch(target.contextId, request, mutationRequestOptions(current), api.fetch);
    intent.current = null;
    await client.invalidateQueries({ queryKey: queryKeys.contextsForConnection(target.connectionId) });
  } });
  return <Grid as="section" columns="single" gap="tight" className="workspace-overview-start">
    <h3>{t("personal.overview.startTitle")}</h3>
    <p>{t("personal.overview.startBody")}</p>
    <form onSubmit={(event) => { event.preventDefault(); if (instructions.trim() !== "" && !start.isPending) start.mutate({ expected_revision: context.revision, instructions }); }}>
      <TextField multiline rows={4} ariaLabel={t("personal.workInstructions")} placeholder={t("personal.overview.startPlaceholder")} value={instructions} onChange={setInstructions} disabled={start.isPending} />
      <FailureNote failure={start.error} />
      <Button type="submit" variant="primary" disabled={instructions.trim() === "" || start.isPending}>{t("personal.overview.start")}</Button>
    </form>
  </Grid>;
}

/** What a failed job recorded, and what can be done about it. Trying again is an ordinary message, which admits a new Run. */
function FailureCard({ api, target, run, folder, onNavigate }: { api: ApiClient; target: ContextTarget; run: DashboardInferenceSummaryViewOutput; folder: string | null; onNavigate: Navigate }) {
  const { openCenter } = useWorkspaceNavigation();
  // Model settings cannot bring a moved folder back; putting the folder back and trying again can.
  const settings = run.failure_cause === "workspace_folder_missing" ? null
    : <Button variant="secondary" size="sm" onClick={() => openCenter("settings", "push", { settingsSection: "models" })}>{t("personal.overview.modelSettings")}</Button>;
  return <Grid as="section" columns="single" gap="tight" className="workspace-overview-failure">
    <h3>{t("personal.overview.failureTitle")}</h3>
    <FailedRunActions api={api} target={target} run={run} folder={folder} onNavigate={onNavigate} extra={settings} />
    <p>{t("personal.overview.failureKept")}</p>
  </Grid>;
}

export function WorkspaceBriefing({ api, target, progress, directory = [], failures = [], onNavigate }: {
  api: ApiClient;
  target: ContextTarget;
  progress?: DashboardContextProgressViewOutput;
  directory?: readonly DashboardContextDirectoryItemViewOutput[];
  failures?: readonly FailedRead[];
  onNavigate: Navigate;
}) {
  const owner = directory.find(item => item.context_id === target.contextId);
  const results = useContextResultsQuery(api, target);
  const context = useContextDetailQuery(api, target);
  const state = useContextStateQuery(api, target);
  const receiptQueries = useWorkReceiptPages(api, target, directory);
  const heldReceipts = useHeldReads(receiptQueries);
  const receipts = receiptQueries.map((query, index) => ({ query, read: heldReceipts[index] ?? query }));
  const pages = receipts.flatMap(({ query }) => query.data === undefined ? [] : [query.data]);
  const entries = pages.flatMap(page => receiptEntries(page));
  const pending = new Map((progress?.pending_requests ?? []).map(request => [request.message_id, request]));
  for (const page of pages) for (const request of page.pending_requests ?? []) pending.set(request.message_id, request);
  const reads = [...failures];
  for (const { query, read } of receipts) if (read.isError) reads.push({ failure: read.error, onRetry: () => { void query.refetch(); }, retrying: query.isFetching });
  const unavailableOwner = owner?.availability === "unavailable" ? owner : null;
  const notice = <AvailabilityNotice connectionId={target.connectionId} unavailable={unavailableOwner !== null} sources={unavailableOwner === null ? [] : [unavailableOwner]} failures={reads} />;
  const activity = <footer><Inline as="a" align="center" gap="tight" className="receipt-link workspace-activity-link" {...activityLink(target, { ...defaultHistory, kind: "history", workspace: true }, onNavigate)}>{t("personal.openWorkspaceActivity")}<CaretRight size={14} aria-hidden="true" /></Inline></footer>;
  if (progress === undefined) return <Grid columns="single" gap="page" className="workspace-overview">{notice}</Grid>;
  const noJob = context.data?.lifecycle === "open" && context.data.instructions.trim() === "" && results.isSuccess && results.data.items.length === 0 && progress.inferences.length === 0 && progress.work_items.length === 0 && pending.size === 0;
  if (noJob && context.data !== undefined) return <Grid columns="single" gap="page" className="workspace-overview">{notice}<OverviewStart api={api} target={target} context={context.data} />{activity}</Grid>;
  const failed = state.data?.status === "failed" ? runsNewestFirst(progress.inferences).find(run => run.phase === "failed") : undefined;
  return <Grid columns="single" gap="page" className="workspace-overview">
    {notice}
    {pending.size === 0 ? null : <Grid as="section" columns="implicit" gap="normal" className="open-request-list"><Cluster as="h2" wrap="nowrap" gap="tight" className="perdura-text-label perdura-text-semibold open-request-heading">
      <StatusDot tone="attention" />{t("personal.openRequests.heading", { count: pending.size })}
    </Cluster>
      <PendingDecisionPager requests={[...pending.values()].sort((left, right) => left.asked_at - right.asked_at)}>{request => {
        const source = entries.find(({ row }) => row.context_id === request.context_id && row.pending_requests?.some(pending => pending.message_id === request.message_id));
        return <div className="workspace-pending-request">
          {source === undefined ? null : <Button className="workspace-request-source" variant="link" size="sm" onClick={() => onNavigate({ ...target, contextId: source.row.context_id }, "progress", { kind: "receipt", workItemId: source.row.work_item_id })}>
            {t("personal.receiptDirectory.requestSource", { title: source.title })}
          </Button>}
          <PendingDecision connectionId={target.connectionId} contextId={request.context_id} channelId={request.channel_id} messageId={request.message_id} />
        </div>;
      }}</PendingDecisionPager>
    </Grid>}
    {failed === undefined ? null : <FailureCard api={api} target={target} run={failed} folder={context.data?.workspace_folder?.path ?? null} onNavigate={onNavigate} />}
    {pages.length === 0 && receipts.some(({ read }) => read.isPending) ? <LoadingIndicator label={t("app.router.pendingLabel")} /> :
      <ProductSection title={t("personal.navigation.work")}><WorkList items={pages.flatMap(page => listEntries(page, undefined, page.context_id === owner?.context_id && (owner.failed_inference_count ?? 0) > 0 ? owner.latest_inference : null))} connectionId={target.connectionId} onNavigate={onNavigate} /></ProductSection>}
    {context.data?.layer !== "personal" ? <ContextNamespace quietEmpty target={target} onNavigate={onNavigate} /> : null}
    {activity}
  </Grid>;
}
