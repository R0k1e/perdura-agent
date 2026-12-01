import { Cluster, Grid } from "@/primitives/StyleUtilities";
import { useState, type ReactNode } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { cancelEventUiApiV1ContextsContextIdEventsEventIdCancelPost } from "@/generated/ui/client";
import type { DashboardContextEventOutput } from "@/generated/ui/schemas";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { requireApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { Button } from "@/primitives/Button";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { StatusDot } from "@/primitives/StatusDot";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { EventRecentRuns } from "./EventRecentRuns";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { useContextProgressQuery } from "@/domains/personal/contextQueries";
import { useContextEvents, useContextEventActivity } from "./eventsQueries";
import { EventFireRow } from "./EventFireRow";
import { useResumeSubscription } from "./useResumeSubscription";
import { actionBody, lastRunSummary, presentedSubscription, sourceReadinessNote, sourceRecordFields, triggerExecutionSummary, triggerScheduleFacts, triggerTitle } from "./eventsFormat";

function EventActionBody({ action }: { action: DashboardContextEventOutput["action"] }) {
  const body = actionBody(action);
  const [expanded, setExpanded] = useState(false);
  const shown = expanded || !body.collapses;
  return <section>
    <h3>{t("events.detail.action")}</h3>
    <p className={body.code ? "personal-event-action personal-event-program" : "personal-event-action"} data-expanded={shown ? "" : undefined}>{body.text}</p>
    {body.collapses ? <Button variant="link" aria-expanded={expanded} onClick={() => setExpanded((current) => !current)}>{t(expanded ? "events.detail.collapseAction" : "events.detail.fullAction")}</Button> : null}
    {body.facts.length === 0 ? null : <dl>{body.facts.map((field) => <div key={field.label}><dt>{field.label}</dt><dd>{field.value}</dd></div>)}</dl>}
  </section>;
}

export function ContextEventDetail({ target, eventId, activityId, onNavigate, onClose, headerActions }: {
  target: ContextTarget;
  eventId: string;
  activityId: string | null;
  onNavigate: (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;
  onClose: () => void;
  headerActions?: ReactNode;
}) {
  const { api } = useConnectionApi(target.connectionId);
  const client = useQueryClient();
  const events = useContextEvents(api, target);
  const heldUntil = useContextProgressQuery(api, { ...target, runId: null }).data?.firings_held_until ?? null;
  const activity = useContextEventActivity(api, target, eventId, activityId !== null);
  const [confirming, setConfirming] = useState(false);
  const resume = useResumeSubscription(api, target, eventId);
  const cancel = useMutation({ mutationFn: async () => {
    await cancelEventUiApiV1ContextsContextIdEventsEventIdCancelPost(target.contextId, eventId, mutationRequestOptions(createMutationIntent({ contextId: target.contextId, eventId })), requireApiClient(api, "Cancel Context event").fetch);
    await Promise.all([client.invalidateQueries({ queryKey: queryKeys.contextEvents(target.connectionId, target.contextId) }), client.invalidateQueries({ queryKey: queryKeys.contextProgress(target.connectionId, target.contextId) })]);
    setConfirming(false);
  }, onError: () => setConfirming(false) });
  if (confirming) return <ConfirmDialog open title={t("events.row.cancelConfirmPrompt")} detail={t("events.cancel.confirmConsequence")} confirmLabel={t("events.row.confirmCancel")} working={cancel.isPending} onCancel={() => setConfirming(false)} onConfirm={() => cancel.mutate()} />;
  const current = events.data?.find((rule) => rule.event_id === eventId);
  return <AppDialog open className="personal-event-dialog" headerActions={headerActions} onClose={onClose} title={current === undefined ? t("personal.historyEvents") : triggerTitle(current)} heightTier="document" peek>
    {api === null ? <SourceUnavailable /> : <ContextQueryView connectionId={target.connectionId} query={events}>{(rules) => {
      const rule = rules.find((candidate) => candidate.event_id === eventId);
      if (rule === undefined) return <p role="status">{t("personal.eventUnavailable")}</p>;
      const status = presentedSubscription(rule, heldUntil);
      const schedule = triggerScheduleFacts(status.rule);
      const record = sourceRecordFields(rule);
      const readiness = sourceReadinessNote(rule);
      return <Grid as="article" columns="single" gap="loose" className="personal-event-detail">
        <Cluster as="header" gap="normal" className="personal-event-status"><StatusDot tone={status.tone} /><span>{status.label}</span>{readiness == null ? null : <span className={rule.source_runtime === "failed" ? "personal-event-failure" : "personal-event-source"}>{readiness}</span>}</Cluster>
        <Grid columns="implicit" gap="page" className="personal-event-configuration">
          <section>
            <h3>{t("events.detail.schedule")}</h3>
            <p>{schedule.schedule}</p>
            {schedule.timezone == null && schedule.nextAt == null ? null : <dl>
              {schedule.timezone == null ? null : <div><dt>{t("events.source.timezoneLabel")}</dt><dd>{schedule.timezone}</dd></div>}
              {schedule.nextAt == null ? null : <div><dt>{t("events.detail.nextFire")}</dt><dd>{schedule.nextAt}</dd></div>}
            </dl>}
          </section>
          <EventActionBody key={rule.event_id} action={rule.action} />
          <section>
            <h3>{t("events.detail.execution")}</h3>
            <p>{triggerExecutionSummary(rule, { source: false })}</p>
            {lastRunSummary(rule) == null ? null : <p className="personal-event-last-run">{lastRunSummary(rule)}</p>}
            {activityId === null ? null : <ContextQueryView connectionId={target.connectionId} query={activity}>{(records) => {
              const recorded = records.filter((item) => item.activity_id === activityId);
              if (recorded.length === 0) return <p>{t("events.fireTimeline.empty")}</p>;
              return recorded.map((item) => <EventFireRow key={item.activity_id} item={item} />);
            }}</ContextQueryView>}
          </section>
          {activityId === null && rule.action.kind !== "msg" ? <EventRecentRuns target={target} eventId={rule.event_id} /> : null}
          <DisclosurePanel summary={t("events.detail.sourceRecord")}><dl>{record.map((field) => <div key={field.label}><dt>{field.label}</dt><dd>{field.value}</dd></div>)}</dl></DisclosurePanel>
        </Grid>
        {cancel.isError ? <FailureNote failure={cancel.error} /> : null}
        {resume.isError ? <FailureNote failure={resume.error} /> : null}
        <Cluster as="footer" gap="loose" className="personal-event-actions">{rule.origin !== "runtime" && rule.status === "paused" ? <Button variant="primary" className="personal-event-resume" disabled={resume.isPending} onClick={() => resume.mutate()}>{t("events.row.resume")}</Button> : null}<Button variant="secondary" onClick={() => onNavigate({ ...target, runId: null }, "records", { kind: "history", filter: "events", range: "all", workItemId: null, eventId })}>{t("events.row.viewRecords")}</Button>{rule.origin === "runtime" ? <span>{t("personal.runtimeEventReadOnly")}</span> : rule.status !== "active" && rule.status !== "paused" ? null : <Button variant="danger" onClick={() => setConfirming(true)}>{t("events.row.stopTrigger")}</Button>}</Cluster>
      </Grid>;
    }}</ContextQueryView>}
  </AppDialog>;
}
