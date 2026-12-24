import { Grid, Text } from "@/primitives/StyleUtilities";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { codeRunLabel } from "./codeRunDetailModel";
import { codeRunStatusLabel } from "./format";
import { useQuery } from "@tanstack/react-query";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { dashboardContextWorkItem } from "@/generated/ui/client";
import { requireApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { SectionEmptyNote } from "@/primitives/SectionEmptyNote";
import { PageHead } from "@/shell/PageHead";
import { ProductSection } from "@/shell/ProductPage";
import { useContextProgressQuery, useContextResultsQuery, useContextRunsQuery } from "@/domains/personal/contextQueries";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { planItemStatus } from "@/domains/personal/pageStatus";

type Navigate = (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;

/**
 * A plan item's detail: its state, the Run that created it, its
 * completion conditions, its prerequisites and their state, its results, and
 * the CodeRuns that changed it.
 */
export function ContextWorkItemDetail({ target, workItemId, onNavigate }: { target: ContextTarget; workItemId: string; onNavigate: Navigate }) {
  const { api } = useConnectionApi(target.connectionId);
  const live = { ...target, inferenceId: null };
  const progress = useContextProgressQuery(api, live);
  const detail = useQuery({ queryKey: [...queryKeys.contextScope(target.connectionId, target.contextId), "work-item", workItemId], queryFn: ({ signal }) => dashboardContextWorkItem(target.contextId, workItemId, { signal }, requireApiClient(api, "Context WorkItem").fetch), enabled: api !== null });
  const runs = useContextRunsQuery(api, live);
  const results = useContextResultsQuery(api, live);
  if (api === null) return <SourceUnavailable />;
  const runName = (inferenceId: string) => interactionTitle(runs.data?.items.find((run) => run.inference_id === inferenceId)?.name ?? inferenceId);
  return <ContextQueryView connectionId={target.connectionId} query={progress}>{(document) => <ContextQueryView connectionId={target.connectionId} query={detail}>{(item) => {
    return <Grid as="article" columns="single" gap="0" className="subject-page subject-sections">
      <PageHead title={item.goal} status={item.phase === "cancelled" && (item.cancellation_outcome === "failed" || item.cancellation_outcome === "abandoned") ? { tone: item.cancellation_outcome === "failed" ? "danger" : "neutral", word: t(`personal.workCancellation.${item.cancellation_outcome}`) } : planItemStatus(item, document.work_items)} meta={item.created_by_inference_id == null ? [] : [t("personal.createdByRun", { name: runName(item.created_by_inference_id) })]} />
      <Grid columns="single" gap="page" className="subject-sections">
        {item.done_when === null ? null : <ProductSection title={t("personal.completionConditions")}><Grid as="ul" columns="single" gap="tight" className="subject-bullets">{item.done_when.map((condition, index) => <li key={index}>{condition}</li>)}</Grid></ProductSection>}
        <ProductSection title={t("personal.views.results")}>{item.result_ids.length === 0 ? <SectionEmptyNote statement={t("personal.planItemNoResults")} /> : <ul className="subject-rows">{item.result_ids.map((submissionId) => <li key={submissionId}><Button variant="link" onClick={() => onNavigate(live, "progress", { kind: "submission", submissionId })}>{results.data?.items.find((submission) => submission.result_id === submissionId)?.title ?? t("personal.openResult")}</Button></li>)}</ul>}</ProductSection>
        {item.evidence.length === 0 ? null : <ProductSection title={t("personal.linkedWorkRecords")}><ul className="subject-rows">{item.evidence.map((evidence, index) => <li key={index}>
          <Grid as="span" columns="single" gap="tight" className="subject-row-copy"><Text role="metadata" className="subject-row-meta">{evidence.sender}</Text>
          {evidence.message_id !== null && evidence.channel_id !== null ? <Button variant="row" className="subject-row-link" onClick={() => onNavigate(live, "conversation", { kind: "message", channelId: evidence.channel_id!, messageId: evidence.message_id! })}>{evidence.preview ?? t("personal.activityDetails")}</Button> : <><span>{evidence.preview}</span><Text role="metadata" className="subject-row-meta">{t("personal.workEvidenceUnavailable")}</Text></>}
          </Grid>
        </li>)}</ul></ProductSection>}
        <ProductSection title={t("personal.planItemCodeRuns")}>{item.code_runs.length === 0 ? <SectionEmptyNote statement={t("personal.planItemNoCodeRuns")} /> : <ol className="subject-rows subject-rows--keyed">{item.code_runs.map((codeRun) => <li key={codeRun.code_run_id}>
          <Grid as="span" columns="single" gap="tight" className="subject-row-copy"><Button className="records-code-run" variant="row" onClick={() => onNavigate({ connectionId: target.connectionId, contextId: codeRun.context_id, inferenceId: codeRun.inference_id }, "records", { kind: "code_run", codeRunId: codeRun.code_run_id })}>{codeRunLabel(codeRun)}</Button>
          <Text role="metadata" className="subject-row-meta">{codeRunStatusLabel(codeRun.status)} · <time dateTime={new Date(codeRun.submitted_at * 1000).toISOString()}>{formatAbsoluteInstant(codeRun.submitted_at)}</time></Text>
          <Text role="metadata" className="subject-row-meta">{codeRun.work_item_transitions.filter((change) => change.work_item_id === workItemId).map((change) => t(`personal.workTransition.${change.transition}`)).join(", ")}</Text></Grid>
        </li>)}</ol>}</ProductSection>
      </Grid>
    </Grid>;
  }}</ContextQueryView>}</ContextQueryView>;
}
