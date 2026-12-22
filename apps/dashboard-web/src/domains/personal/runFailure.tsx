import { Grid, Row } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useCodeRuns } from "@/domains/workbench/codeRunQueries";
import { isFailedCodeRun } from "@/domains/workbench/format";
import { dashboardContextRetry, getDashboardInferenceDiagnosisUrl } from "@/generated/ui/client";
import type { DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { ApiClient } from "@/infra/platform/apiClient";
import { FailureDetails, FailureNote, ModelFailureDetails, modelFailureReason } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";
import { Button } from "@/primitives/Button";
import { useDownloadFile } from "@/primitives/useDownloadFile";
import { useContextRunQuery, useContextStateQuery } from "./contextQueries";

type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;
type FailedRun = Pick<DashboardInferenceSummaryViewOutput, "inference_id" | "failure" | "failure_cause" | "failure_limit" | "model_failure">;

/** Why a Run failed, in one short sentence from its recorded cause, the declared limit it reached, or its failed model request's code; never its recorded system text. */
export function failureCause(run: Pick<FailedRun, "failure_cause" | "failure_limit" | "model_failure">): string {
  if (run.model_failure != null) return modelFailureReason(run.model_failure);
  if (run.failure_cause === "limit_reached" && run.failure_limit != null) return t(`personal.runFailure.limit.${run.failure_limit}`);
  return t(`personal.runFailure.cause.${run.failure_cause ?? "unknown"}`);
}

/**
 * See details opens the failed CodeRun, else the Run's records. Try again retries the failed work through the Context's retry control,
 * offered only while that control still accepts it: for the Context's latest work, unless the Agent itself reported the failure.
 */
function useFailedRunActions(api: ApiClient, target: ContextTarget, run: FailedRun, onNavigate: Navigate, retryable: boolean) {
  const client = useQueryClient();
  const context = { ...target, inferenceId: null };
  const state = useContextStateQuery(api, context);
  const failedRun = { ...target, inferenceId: run.inference_id };
  const codeRuns = useCodeRuns(api, failedRun);
  const failedCodeRun = codeRuns.data?.pages.flatMap(page => page.items).filter(codeRun => isFailedCodeRun(codeRun.status)).sort((left, right) => right.number - left.number)[0];
  const retry = useMutation({
    mutationFn: async (revision: number) => {
      const intent = createMutationIntent({ expected_revision: revision });
      return dashboardContextRetry(target.contextId, { expected_revision: intent.expected_revision }, mutationRequestOptions(intent), api.fetch);
    },
    onSuccess: next => client.setQueryData(queryKeys.contextState(target.connectionId, target.contextId), next),
    onSettled: () => client.invalidateQueries({ queryKey: queryKeys.contextScope(target.connectionId, target.contextId) }),
  });
  const revision = state.data?.control_revision;
  return {
    openDetails: () => onNavigate(failedRun, "records", failedCodeRun === undefined ? { kind: "inference" } : { kind: "code_run", codeRunId: failedCodeRun.code_run_id }),
    retry: !retryable || run.failure_cause === "agent_reported" ? null : { start: () => { if (revision !== undefined) retry.mutate(revision); }, disabled: revision === undefined || retry.isPending, error: retry.error },
  };
}

// `retryable` is false where the runtime no longer retries this Run: newer work followed it.
type FailedRunProps = { api: ApiClient; target: ContextTarget; run: FailedRun; onNavigate: Navigate; extra?: ReactNode; folder?: string | null; retryable?: boolean };

/** What can be done about a failed job, for a place that already states its cause. */
function FailedRunButtons({ api, target, run, onNavigate, extra, retryable = true }: FailedRunProps) {
  const { openDetails, retry } = useFailedRunActions(api, target, run, onNavigate, retryable);
  const archive = useDownloadFile();
  const exportRun = () => archive.download(() => api.fetch(getDashboardInferenceDiagnosisUrl(target.contextId, run.inference_id)));
  return <>
    <FailureNote failure={retry?.error ?? null} />
    <FailureNote failure={archive.error} />
    <Row gap="normal" className="run-failure-actions">
      {retry === null ? null : <Button variant="primary" size="sm" disabled={retry.disabled} onClick={retry.start}>{t("personal.overview.tryAgain")}</Button>}
      {extra}
      <Button variant="secondary" size="sm" onClick={openDetails}>{t("personal.runFailure.details")}</Button>
      <Button variant="secondary" size="sm" disabled={archive.downloading} onClick={() => { void exportRun(); }}>{t("personal.runFailure.export")}</Button>
    </Row>
  </>;
}

export function FailedRunActions(props: FailedRunProps) {
  const { run, folder } = props;
  return <>
    <p className="run-failure-cause">{failureCause(run)}</p>
    {run.failure_cause === "workspace_folder_missing" && folder != null ? <p className="run-failure-remedy">{t("personal.overview.folderMissing", { path: folder })}</p> : null}
    {run.failure_cause === "agent_reported" && run.failure != null ? <blockquote className="run-failure-reason">{run.failure}</blockquote> : null}
    <FailedRunButtons {...props} />
    {/* The runtime's recorded sentence is in its own words, so it stays technical detail beside the typed cause. */}
    {run.failure_cause === "agent_reported" ? null : run.model_failure != null ? <ModelFailureDetails failure={run.model_failure} /> : run.failure == null ? null : <FailureDetails evidence={run.failure} />}
  </>;
}

/** After a conversation Message whose Run failed. A Run the progress read no longer carries is read by itself. */
export function ConversationRunFailure({ run, inferenceId, ...props }: { api: ApiClient; target: ContextTarget; inferenceId: string; run?: FailedRun; retryable: boolean; onNavigate: Navigate; folder?: string | null }) {
  const detail = useContextRunQuery(props.api, run === undefined ? { ...props.target, inferenceId } : null);
  const shown = run ?? detail.data?.inference;
  if (shown === undefined) return null;
  return <div className="conversation-failure-slot"><Grid as="section" columns="implicit" gap="tight" className="conversation-run-failure run-failure-card" role="status" aria-label={t("personal.overview.failureTitle")} data-run-id={inferenceId}>
    <FailedRunActions {...props} run={shown} />
  </Grid></div>;
}
