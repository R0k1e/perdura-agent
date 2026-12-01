import { useEffect, useState, type ComponentProps } from "react";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { CreateWorkDialog } from "./CreateWorkDialog";
import { ContextRunNamespace } from "@/domains/workbench/ContextRunNamespace";
import { useRunExecutionStream } from "./useRunExecutionStream";
import { useContextSteps } from "@/domains/workbench/contextStepQueries";
import { Button } from "@/primitives/Button";
import { FailureNote } from "@/infra/platform/failurePresentation";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { t } from "@/infra/i18n/t";
import { ContextQueryView, RetryableFailure, SourceUnavailable } from "./ContextQueryView";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { WorkDirectory } from "./WorkDirectory";
import { WorkExecution, WorkSubmission, WorkSubmissionActions, WorkSubmissionHead } from "./WorkCollections";
import { useWorkspaceReceipts } from "./useReceipt";
import { useMarkSeen } from "./useMarkSeen";
import { usePersonalContextQuery, useContextDirectoryQuery, useContextProgressQuery, useContextResultQuery, useContextRunQuery, useSubmissionPrimaryText, viewWorkspaceTitle } from "./contextQueries";

type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;

export function WorkDirectoryRoute({ connectionId, onNavigate }: { connectionId: string | null; onNavigate: Navigate }) {
  const [creating, setCreating] = useState(false);
  const connection = useConnectionApi(connectionId);
  const query = useContextDirectoryQuery(connection.api, connection.connectionId);
  const personal = usePersonalContextQuery(connection.api, connection.connectionId);
  if (connection.connectionId === null) return <SourceUnavailable />;
  const selectedConnectionId = connection.connectionId;
  return <><ContextQueryView connectionId={connectionId} query={personal}>{(identity) => <ContextQueryView connectionId={connectionId} query={query}>{(directory) => <WorkDirectory observedAt={directory.observed_at} receivedAt={query.dataUpdatedAt} onCreateWork={() => setCreating(true)} personalContextId={identity.context_id} connectionId={selectedConnectionId} api={connection.api} items={directory.items} onOpen={(target) => onNavigate(target, "progress")} />}</ContextQueryView>}</ContextQueryView>{creating && connection.api !== null ? <CreateWorkDialog api={connection.api} connectionId={selectedConnectionId} onClose={() => setCreating(false)} onCreated={(target) => onNavigate(target, "progress")} /> : null}</>;
}

export function WorkSubmissionDialog({ target, submissionId, onNavigate, onClose }: { target: ContextTarget; submissionId: string; onNavigate: Navigate; onClose: () => void }) {
  const { api } = useConnectionApi(target.connectionId);
  const query = useContextResultQuery(api, target, submissionId);
  const submission = query.data?.submission;
  const markSeen = useMarkSeen(api, target.connectionId);
  useEffect(() => { const subject = submission?.series_id ?? submission?.work_item_id; if (submission !== undefined && subject != null) markSeen(submission.context_id, "result", subject, submission.version); }, [markSeen, submission]);
  const progress = useContextProgressQuery(api, submission === undefined ? null : { connectionId: target.connectionId, contextId: submission.context_id, runId: null });
  const directory = useContextDirectoryQuery(api, target.connectionId);
  const personal = usePersonalContextQuery(api, target.connectionId);
  const workspace = directory.data?.items.find(item => item.context_id === submission?.context_id || item.descendant_context_ids?.includes(submission?.context_id ?? ""));
  const sourceLabel = submission === undefined ? null : submission.context_id === personal.data?.context_id
    ? personal.data.title ?? t("personal.personalAgent")
    : viewWorkspaceTitle(workspace);
  const receiptDirectory = useWorkspaceReceipts(api, submission != null && personal.data != null && submission.context_id !== personal.data.context_id ? { ...target, contextId: submission.context_id, runId: null } : null);
  const receiptItems = (receiptDirectory.data?.items ?? []).filter(item => item.results.some(result => result.context_id === target.contextId && result.result_id === submissionId));
  const primary = useSubmissionPrimaryText(api, target.connectionId, submission ?? { context_id: target.contextId, primary_resource_id: null });
  const open = (next: { result_id: string }) => onNavigate({ ...target, runId: null }, "progress", { kind: "submission", submissionId: next.result_id });
  return <AppDialog open onClose={onClose} title={submission?.title ?? t("personal.views.results")} heightTier="document" peek className="result-dialog" headerActions={submission === undefined ? null : <>{receiptItems.length === 1 ? <Button variant="secondary" size="sm" onClick={() => onNavigate({ ...target, runId: null }, "progress", { kind: "receipt", workItemId: receiptItems[0]!.work_item_id })}>{t("personal.receiptDirectory.open")}</Button> : null}<WorkSubmissionActions submission={submission} versions={query.data?.versions ?? []} onVersion={open} text={primary.data} /></>} headerContent={submission === undefined ? undefined : <WorkSubmissionHead submission={submission} sourceLabel={sourceLabel} />}>
    {api === null ? <SourceUnavailable /> : <ContextQueryView connectionId={target.connectionId} query={query}>{(result) => <WorkSubmission submission={result.submission} text={primary.data} connectionId={target.connectionId}
      workItemLabel={(workItemId, index) => progress.data?.work_items.find((item) => item.work_item_id === workItemId)?.goal ?? `${t("personal.activityRelatedPlan")} ${index + 1}${progress.isError ? ` · ${t("personal.unavailable")}` : ""}`}
      onWorkItem={(workItemId) => onNavigate({ connectionId: target.connectionId, contextId: result.submission.context_id, runId: null }, "progress", { kind: "work_item", workItemId })}
      onOpenFile={(location) => onNavigate({ connectionId: target.connectionId, contextId: location.source_context_id, runId: null }, "files", { kind: "file", root: location.root, path: location.relative_path })}
      onOpenWorkspace={() => onNavigate({ connectionId: target.connectionId, contextId: result.submission.context_id, runId: null }, "progress", null)} />}</ContextQueryView>}
  </AppDialog>;
}

export function WorkExecutionRoute({ target, onNavigate, onClose }: { target: ContextTarget; onNavigate: Navigate; onClose?: () => void }) {
  const { api } = useConnectionApi(target.connectionId);
  const query = useContextRunQuery(api, target);
  const steps = useContextSteps(api, target);
  useRunExecutionStream(api, target);
  const body = api === null ? <SourceUnavailable /> : <ContextQueryView connectionId={target.connectionId} query={query}>{(detail) => <WorkExecution receivedAt={query.dataUpdatedAt} detail={detail} showTitle={onClose === undefined}
    namespace={<ExecutionNamespace connectionId={target.connectionId} step={detail.observed_namespace_step} onNavigate={onNavigate} />}
    steps={steps.data?.pages.flatMap((page) => page.items) ?? []} stepPaging={<ExecutionStepPaging connectionId={target.connectionId} steps={steps} />}
    onOpenStep={(stepId) => onNavigate(target, "records", { kind: "step", stepId })} />}</ContextQueryView>;
  if (onClose === undefined) return body;
  return <AppDialog open peek heightTier="document" title={query.data === undefined ? t("personal.activityExecutionRecord") : interactionTitle(query.data.run.name)} onClose={onClose}
    headerActions={<Button variant="secondary" size="sm" onClick={() => onNavigate(target, "records")}>{t("personal.openRunPage")}</Button>}>
    {body}
  </AppDialog>;
}

function ExecutionNamespace({ connectionId, step, onNavigate }: { connectionId: string; step: ComponentProps<typeof ContextRunNamespace>["step"] | null; onNavigate: Navigate }) {
  return step === null ? <p className="status-note">{t("personal.noRecordedNamespace")}</p> : <ContextRunNamespace connectionId={connectionId} step={step} onNavigate={onNavigate} />;
}

function ExecutionStepPaging({ connectionId, steps }: { connectionId: string; steps: ReturnType<typeof useContextSteps> }) {
  if (steps.isPending) return <LoadingIndicator layout="block" label={t("app.router.pendingLabel")} />;
  if (steps.isError && !steps.isFetchNextPageError) return <RetryableFailure connectionId={connectionId} failure={steps.error} onRetry={() => { void steps.refetch(); }} />;
  return <>
    {steps.isFetchNextPageError ? <FailureNote failure={steps.error} /> : null}
    {steps.hasNextPage ? <Button variant="secondary" disabled={steps.isFetchingNextPage} onClick={() => { void steps.fetchNextPage(); }}>{t("personal.loadMoreSteps")}</Button> : null}
  </>;
}
