import { useState } from "react";
import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";
import type { ContextEventOutput, UnreadableContextEvent } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { ApiClient } from "@/infra/platform/apiClient";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { Button } from "@/primitives/Button";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { StatusDot } from "@/primitives/StatusDot";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { CaretRight, Lightning } from "@phosphor-icons/react";
import { pauseReasonNote, presentedSubscription, triggerExecutionSummary, triggerScheduleLine, triggerTitle } from "./eventsFormat";
import { useContextEvents, useUnreadableEvents } from "./eventsQueries";
import { useCancelSubscription } from "./useCancelSubscription";
import { useResumeSubscription } from "./useResumeSubscription";

const STATUS_ORDER: Readonly<Record<ContextEventOutput["status"], number>> = { active: 0, paused: 1, exhausted: 2, cancelled: 3 };

function RuleRow({ api, target, rule, onOpen }: { api: ApiClient | null; target: ContextTarget; rule: ContextEventOutput; onOpen: () => void }) {
  const resume = useResumeSubscription(api, target, rule.event_id);
  const pauseReason = pauseReasonNote(rule);
  const status = presentedSubscription(rule);
  const facts = [status.label, triggerScheduleLine(rule), triggerExecutionSummary(rule), ...(pauseReason == null ? [] : [pauseReason])];
  return <Grid as="li" columns="implicit" gap="tight-loose" className="trigger-rule" data-event-id={rule.event_id}>
    <Row as="strong" align="center" gap="normal" className="trigger-rule-name"><StatusDot tone={status.tone} /><span>{triggerTitle(rule)}</span></Row>
    <Row align="center" gap="normal" className="trigger-rule-actions">{rule.status === "paused" ? <Button variant="primary" size="sm" className="trigger-rule-resume" disabled={resume.isPending} onClick={() => resume.mutate()}>{t("events.row.resume")}</Button> : null}<Button variant="icon" className="trigger-rule-details" aria-label={t("events.triggers.details")} onClick={onOpen}><CaretRight size={16} aria-hidden="true" /></Button></Row>
    <Text as="small" role="metadata" className="trigger-rule-facts">{facts.join(" · ")}</Text>
    {resume.isError ? <FailureNote className="trigger-rule-failure" failure={resume.error} /> : null}
  </Grid>;
}

/** A rule whose stored row is damaged: nothing of it is known, and it can only be removed. */
function UnreadableRuleRow({ api, target, rule }: { api: ApiClient | null; target: ContextTarget; rule: UnreadableContextEvent }) {
  const [confirming, setConfirming] = useState(false);
  const cancel = useCancelSubscription(api, target, rule.event_id, () => setConfirming(false));
  return <Grid as="li" columns="implicit" gap="tight-loose" className="trigger-rule" data-event-id={rule.event_id} data-unreadable="">
    <Row as="strong" align="center" gap="normal" className="trigger-rule-name"><StatusDot tone="danger" /><span>{t("events.triggers.unreadable")}</span></Row>
    <Row align="center" gap="normal" className="trigger-rule-actions"><Button variant="danger" size="sm" className="trigger-rule-remove" disabled={cancel.isPending} onClick={() => setConfirming(true)}>{t("events.triggers.remove")}</Button></Row>
    <Text as="small" role="metadata" className="trigger-rule-facts">{t("events.triggers.unreadableBody", { record: `${rule.unreadable.kind} ${rule.unreadable.key}` })}</Text>
    {cancel.isError ? <FailureNote className="trigger-rule-failure" failure={cancel.error} /> : null}
    {confirming ? <ConfirmDialog open title={t("events.triggers.removePrompt")} detail={t("events.triggers.removeConsequence")} confirmLabel={t("events.triggers.remove")} working={cancel.isPending} onCancel={() => setConfirming(false)} onConfirm={() => cancel.mutate()} /> : null}
  </Grid>;
}

/** The rules an Agent set up for this Context. The runtime's own watchers are not rules a person reads here. */
export function ContextTriggersRoute({ target, onNavigate }: { target: ContextTarget; onNavigate: (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void }) {
  const live = { ...target, inferenceId: null };
  const { api } = useConnectionApi(target.connectionId);
  const rules = useContextEvents(api, live);
  const damaged = useUnreadableEvents(api, live).data ?? [];
  if (api === null) return <SourceUnavailable />;
  return <ContextQueryView connectionId={target.connectionId} query={rules}>{(items) => {
    const listed = items.filter(rule => rule.origin === "agent").sort((left, right) => STATUS_ORDER[left.status] - STATUS_ORDER[right.status]);
    return <div className="triggers">
      {listed.length + damaged.length === 0 ? <SurfaceEmptyState icon={<Lightning size={24} />} title={t("events.triggers.emptyTitle")} body={t("events.triggers.emptyBody")} /> : <><ol className="trigger-rules">{damaged.map(rule => <UnreadableRuleRow key={rule.event_id} api={api} target={live} rule={rule} />)}{listed.map(rule => <RuleRow key={rule.event_id} api={api} target={live} rule={rule} onOpen={() => onNavigate(live, "triggers", { kind: "event", eventId: rule.event_id, activityId: null })} />)}</ol><p className="triggers-note">{t("events.triggers.createdByAgent")}</p></>}
    </div>;
  }}</ContextQueryView>;
}
