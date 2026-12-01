import { Grid, Text } from "@/primitives/StyleUtilities";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { useContextActivity } from "@/domains/personal/activityQueries";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { stepNumber } from "@/infra/stepNumber";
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
import { planItemStatus, recordedWait } from "@/domains/personal/pageStatus";

type Navigate = (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;

/**
 * A plan item's detail: its state, the Run that created it, its
 * completion conditions, its prerequisites and their state, its results, and
 * the Steps that changed it.
 */
export function ContextWorkItemDetail({ target, workItemId, onNavigate }: { target: ContextTarget; workItemId: string; onNavigate: Navigate }) {
  const { api } = useConnectionApi(target.connectionId);
  const live = { ...target, runId: null };
  const progress = useContextProgressQuery(api, live);
  const detail = useQuery({ queryKey: [...queryKeys.contextScope(target.connectionId, target.contextId), "work-item", workItemId], queryFn: ({ signal }) => dashboardContextWorkItem(target.contextId, workItemId, { signal }, requireApiClient(api, "Context WorkItem").fetch), enabled: api !== null });
  const activity = useContextActivity(api, live, { filter: "steps", range: "all", workItemId, eventId: null });
  const recordedSteps = activity.data?.pages.flatMap(page => page.items).filter(item => item.kind === "step") ?? [];
  const runs = useContextRunsQuery(api, live);
  const results = useContextResultsQuery(api, live);
  if (api === null) return <SourceUnavailable />;
  const runName = (runId: string) => interactionTitle(runs.data?.items.find((run) => run.run_id === runId)?.name ?? runId);
  return <ContextQueryView connectionId={target.connectionId} query={progress}>{(document) => <ContextQueryView connectionId={target.connectionId} query={detail}>{(item) => {
    const wait = item.wait === null ? null : recordedWait(document, item);
    return <Grid as="article" columns="single" gap="0" className="subject-page subject-sections">
      <PageHead title={item.goal} status={item.phase === "cancelled" && (item.cancellation_outcome === "failed" || item.cancellation_outcome === "abandoned") ? { tone: item.cancellation_outcome === "failed" ? "danger" : "neutral", word: t(`personal.workCancellation.${item.cancellation_outcome}`) } : planItemStatus(item, document.work_items)} meta={item.created_by_run_id == null ? [] : [t("personal.createdByRun", { name: runName(item.created_by_run_id) })]} />
      <Grid columns="single" gap="page" className="subject-sections">
        {wait === null ? null : <ProductSection title={t("personal.workState.waiting")}>
          <p>{wait.timerPhrase ?? (wait.subject === null ? planItemStatus(item, document.work_items).word : t("personal.waitingFor", { subject: wait.subject }))}</p>
          {wait.deadlineAt === null ? null : <p>{t("personal.waitingUntil", { at: formatAbsoluteInstant(wait.deadlineAt) })}</p>}
        </ProductSection>}
        {item.done_when === null ? null : <ProductSection title={t("personal.completionConditions")}><Grid as="ul" columns="single" gap="tight" className="subject-bullets">{item.done_when.map((condition, index) => <li key={index}>{condition}</li>)}</Grid></ProductSection>}
        <ProductSection title={t("personal.views.results")}>{item.result_ids.length === 0 ? <SectionEmptyNote statement={t("personal.planItemNoResults")} /> : <ul className="subject-rows">{item.result_ids.map((submissionId) => <li key={submissionId}><Button variant="link" onClick={() => onNavigate(live, "progress", { kind: "submission", submissionId })}>{results.data?.items.find((submission) => submission.result_id === submissionId)?.title ?? t("personal.openResult")}</Button></li>)}</ul>}</ProductSection>
        {item.evidence.length === 0 ? null : <ProductSection title={t("personal.linkedWorkRecords")}><ul className="subject-rows">{item.evidence.map((evidence, index) => <li key={index}>
          <Grid as="span" columns="single" gap="tight" className="subject-row-copy"><Text role="metadata" className="subject-row-meta">{evidence.sender}</Text>
          {evidence.message_id !== null && evidence.channel_id !== null ? <Button variant="row" className="subject-row-link" onClick={() => onNavigate(live, "conversation", { kind: "message", channelId: evidence.channel_id!, messageId: evidence.message_id! })}>{evidence.preview ?? t("personal.activityDetails")}</Button> : <><span>{evidence.preview}</span><Text role="metadata" className="subject-row-meta">{t("personal.workEvidenceUnavailable")}</Text></>}
          </Grid>
        </li>)}</ul></ProductSection>}
        <ProductSection title={t("personal.planItemSteps")}>{item.activity_steps.length === 0 ? <SectionEmptyNote statement={t("personal.planItemNoSteps")} /> : <ol className="subject-rows subject-rows--keyed">{item.activity_steps.map((step) => { const recorded = recordedSteps.find(item => item.kind === "step" && item.context_id === step.context_id && item.run_id === step.run_id && item.step_id === step.step_id); return <li key={`${step.run_id}:${step.step_id}`}>
          <Grid as="span" columns="single" gap="tight" className="subject-row-copy"><Button className="records-step" variant="row" onClick={() => onNavigate({ connectionId: target.connectionId, contextId: step.context_id, runId: step.run_id }, "records", { kind: "step", stepId: step.step_id })}>{t("personal.stepNumber", { number: stepNumber(step.step_seq) })}{recorded?.intent_summary ? ` · ${recorded.intent_summary}` : ""}</Button>
          {recorded === undefined ? null : <Text role="metadata" className="subject-row-meta">{recorded.terminal == null ? t("personal.inProgress") : recorded.terminal.interrupted ? t("personal.activityTerminal.interrupted") : t(`personal.activityTerminal.${recorded.terminal?.kind ?? "completed"}`)} · <time dateTime={new Date(recorded.recorded_at * 1000).toISOString()}>{formatAbsoluteInstant(recorded.recorded_at)}</time></Text>}
          <Text role="metadata" className="subject-row-meta">{step.transitions.map(transition => t(`personal.workTransition.${transition}`)).join(", ")}</Text></Grid>
        </li>; })}</ol>}</ProductSection>
      </Grid>
      <FailureNote failure={activity.error} />
      {activity.hasNextPage ? <Button variant="link" disabled={activity.isFetchingNextPage} onClick={() => { void activity.fetchNextPage(); }}>{t("personal.loadMoreSteps")}</Button> : null}
    </Grid>;
  }}</ContextQueryView>}</ContextQueryView>;
}
