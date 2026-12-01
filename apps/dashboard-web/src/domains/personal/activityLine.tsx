import { Grid, Text } from "@/primitives/StyleUtilities";
import { stepFailureReason } from "@/infra/platform/failurePresentation";
import type { DashboardWorkActivityPageOutput, PermissionRequirementOutput } from "@/generated/ui/schemas";
import { sourceHeadline, sourceKindLabel, type EventSourceKind } from "@/domains/events/eventsFormat";
import { formatSpan } from "@/primitives/span";
import { pluginFacts } from "@/infra/i18n/pluginRequest";
import { approvalTitle, permissionsObject } from "@/infra/i18n/systemLabels";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { stepNumber } from "@/infra/stepNumber";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";

export type ActivityItem = DashboardWorkActivityPageOutput["items"][number];

export function activityIdentity(item: ActivityItem): string {
  return item.kind === "event_fired" && item.spawn != null
    ? JSON.stringify([item.context_id, "subscription", item.event_id])
    : JSON.stringify([item.context_id, item.message_id]);
}

type WorkChange = Extract<ActivityItem, { kind: "work_change" }>;
type Wait = NonNullable<WorkChange["wait"]>;
type WaitSubject = Wait["subjects"][number];
type Permissions = Extract<ActivityItem, { kind: "interaction_request" }>["permissions"];
type EventFact = Extract<ActivityItem, { kind: "event_fired" }>;

/** One recorded value the primary line does not show: a package identity or the original reason. */
export type ActivityDetail = Readonly<{ label: string; value: string }>;

/** One recorded fact as words around its object, and a small line for what explains it. */
export type ActivityLineParts = Readonly<{ lead: string; subject?: string; after?: string; meta?: string; details?: readonly ActivityDetail[] }>;

const WORK_LEADS = {
  "work.created": "created", "work.started": "started", "work.updated": "revised", "work.completed": "completed", "work.cancelled": "cancelled",
  "work.ref.added": "linked", "work.ref.removed": "unlinked",
} as const;

function lastComponent(path: string): string {
  return path.split("/").filter(Boolean).at(-1) ?? path;
}

/** A file source's patterns by name; a named directory keeps its own name in front, so a watched folder is said. */
function fileNames(source: { paths: readonly string[]; directory?: string | null }): string {
  const folder = source.directory ? lastComponent(source.directory) : null;
  const [first, ...rest] = source.paths.map(path => (folder ? `${folder}/${path}` : lastComponent(path)));
  return rest.length === 0 ? first ?? "" : t("personal.activityLine.andMore", { first: first ?? "", count: rest.length });
}

type PermissionObject = PermissionRequirementOutput["object"];

function packageIdentity(object: PermissionObject): readonly ActivityDetail[] {
  if (object.kind === "plugin_binding") return [
    { label: t("personal.activityDetail.package"), value: object.package_name },
    { label: t("personal.activityDetail.context"), value: object.context_id },
    { label: t("personal.activityDetail.instance"), value: object.instance_id },
  ];
  if (object.kind === "plugin_catalog") return [
    { label: t("personal.activityDetail.catalog"), value: object.catalog_identity },
    { label: t("personal.activityDetail.instance"), value: object.instance_id },
  ];
  return [];
}

/** The primary name of one permission, with recorded package identity and the original reason beside it. */
function permissionPresentation(permissions: Permissions): { subject: string; details?: readonly ActivityDetail[] } {
  const requirements = permissions.flatMap(permission => permission.requirements);
  const facts = pluginFacts(permissions);
  const details = [
    ...requirements.flatMap(requirement => packageIdentity(requirement.object)),
    ...(facts === null ? [] : [{ label: t("personal.activityDetail.version"), value: facts.version }, { label: t("personal.activityDetail.digest"), value: facts.content_digest }]),
    ...recordedReasons(permissions).map(reason => ({ label: t("personal.activityDetail.reason"), value: reason })),
  ];
  return { subject: permissionsObject(permissions), ...(details.length === 0 ? {} : { details }) };
}

function waitNoun(subject: WaitSubject): { noun: string; subject?: string; details?: readonly ActivityDetail[] } {
  switch (subject.kind) {
    case "time": return { noun: t("personal.activityLine.waitNoun.time"), subject: formatAbsoluteInstant(subject.at) };
    case "answer": return subject.permissions.length
      ? { noun: t("personal.activityLine.waitNoun.approval"), ...permissionPresentation(subject.permissions) }
      : { noun: t("personal.activityLine.waitNoun.answer"), subject: approvalTitle(subject.title, subject.permissions) };
    case "reply": return { noun: t("personal.activityLine.waitNoun.reply") };
    case "event": return subject.source == null
      ? { noun: t("personal.activityLine.waitNoun.webhook") }
      : "paths" in subject.source
        ? { noun: t("personal.activityLine.waitNoun.file"), subject: fileNames(subject.source) }
        : { noun: t("personal.activityLine.waitNoun.timer"), subject: sourceHeadline(subject.source) };
    case "handle": return { noun: t(`personal.activityLine.waitNoun.handle.${subject.handle_kind}`), ...(subject.label == null ? {} : { subject: subject.label }) };
    case "operation": return subject.tool_names.length
      ? { noun: t("personal.activityLine.waitNoun.tool"), subject: subject.tool_names.join(", ") }
      : { noun: t("personal.activityLine.waitNoun.operation", { count: subject.count }) };
    case "message": return { noun: t("personal.activityLine.waitNoun.message") };
  }
}

function waitLine(item: WorkChange, template: "waitStarted" | "waitResumed" | "waitWithdrawn" | "waitDeadline" | "waitFailed"): ActivityLineParts {
  const [first, ...rest] = item.wait?.subjects ?? [];
  if (first === undefined) return { lead: t(`personal.activityLine.${template}`, { noun: t("personal.activityLine.waitNoun.item") }), subject: item.goal ?? t("personal.activityLine.unknownItem") };
  const { noun, subject, details } = waitNoun(first);
  const wait = item.wait!;
  const meta = template === "waitResumed" ? t("personal.activityLine.waited", { duration: formatSpan(Math.max(0, item.recorded_at - wait.registered_at)) })
    : template === "waitStarted" && wait.deadline_at != null && first.kind !== "answer" ? t("personal.activityLine.waitUntil", { at: formatAbsoluteInstant(wait.deadline_at) }) : undefined;
  return {
    lead: t(`personal.activityLine.${template}`, { noun }),
    ...(subject === undefined ? {} : { subject }),
    ...(rest.length === 0 ? {} : { after: t("personal.activityLine.moreSubjects", { count: rest.length }) }),
    ...(meta === undefined ? {} : { meta }),
    ...(details === undefined ? {} : { details }),
  };
}

function workLine(item: WorkChange): ActivityLineParts {
  const subject = item.goal ?? t("personal.activityLine.unknownItem");
  switch (item.message_name) {
    case "work.wait.registered": return waitLine(item, "waitStarted");
    case "work.wait.resolved": return waitLine(item, "waitResumed");
    case "work.wait.withdrawn": return waitLine(item, "waitWithdrawn");
    case "work.wait.deadline_noticed": return waitLine(item, "waitDeadline");
    case "work.wait.condition_failed": return waitLine(item, "waitFailed");
    case "work.dependency.added":
    case "work.dependency.removed": return { lead: t("personal.activityLine.planItem"), subject, after: t(item.message_name === "work.dependency.added" ? "personal.activityLine.dependsOn" : "personal.activityLine.noLongerDependsOn", { goal: item.prerequisite_goal ?? t("personal.activityLine.unknownItem") }) };
    default: {
      const lead = WORK_LEADS[item.message_name as keyof typeof WORK_LEADS];
      return { lead: t(`personal.activityLine.work.${lead ?? "changed"}`), subject, ...(item.note == null ? {} : { meta: item.note }) };
    }
  }
}

/** Every recorded reason, once. Identical wording is one value; different permissions keep their own. */
function recordedReasons(permissions: Permissions): readonly string[] {
  const seen = new Set<string>();
  const reasons: string[] = [];
  for (const permission of permissions) {
    if (permission.boundaries.length > 0 || seen.has(permission.reason)) continue;
    seen.add(permission.reason);
    reasons.push(permission.reason);
  }
  return reasons;
}

const REQUEST_HANDLING: Readonly<Record<string, TranslationKey>> = {
  delivery_pending: "personal.briefing.handling.delivery_pending",
  awaiting_response: "personal.briefing.handling.awaiting_response",
  answered: "personal.briefing.handling.answered",
  delivery_failed: "personal.briefing.handling.delivery_failed",
  invalid: "personal.briefing.handling.invalid",
  unanswerable: "personal.briefing.handling.unanswerable",
};

/** Current handling of this request. Missing or unavailable is never called answered. */
function requestHandlingMeta(handling: string | null | undefined): string {
  const key = handling == null ? undefined : REQUEST_HANDLING[handling];
  return key === undefined ? t("personal.briefing.handlingUnavailable") : t(key);
}

/** What the person chose or wrote, led by the answer itself; the question it answered is the note. */
function chosenLine(labels: readonly string[], customText: string, title: string): ActivityLineParts {
  const answer = [...labels, ...(customText === "" ? [] : [customText])].join(", ");
  return answer === "" ? { lead: t("personal.activityLine.chose"), subject: title } : { lead: t("personal.activityLine.chose"), subject: answer, meta: title };
}

function responseLine(item: Extract<ActivityItem, { kind: "interaction_response" }>): ActivityLineParts {
  const summary = item.summary;
  const title = approvalTitle(item.request_title, item.request_permissions);
  switch (summary.intent) {
    case "approval": {
      const presented = item.request_permissions.length ? permissionPresentation(item.request_permissions) : { subject: title };
      return { lead: t(item.answered_by_policy === true ? (summary.decision === "deny" ? "personal.activityLine.deniedByPolicy" : "personal.activityLine.allowedByPolicy") : summary.decision === "deny" ? "personal.activityLine.denied" : summary.decision === "always" ? "personal.activityLine.allowedAlways" : "personal.activityLine.allowedOnce"), ...presented };
    }
    case "confirmation": return { lead: t(summary.confirmed ? "personal.activityLine.answeredYes" : "personal.activityLine.answeredNo"), subject: title };
    case "collect_input": return { lead: t(summary.rejected ? "personal.activityLine.declined" : "personal.activityLine.answered"), subject: title };
    case "collect_secret": return { lead: t(summary.rejected ? "personal.activityLine.declined" : "personal.activityLine.provided"), subject: title };
    case "choose_one": return chosenLine(summary.selected_label == null ? [] : [summary.selected_label], summary.custom_text, title);
    case "choose_many": return chosenLine(summary.selected_labels, summary.custom_text, title);
  }
}

function eventSubject(source: EventFact["source"], kind: EventSourceKind): { lead: string; subject: string } {
  if (source == null) return { lead: t("personal.activityLine.eventFrom"), subject: sourceKindLabel(kind) };
  return "paths" in source
    ? { lead: t("personal.activityLine.eventFile"), subject: fileNames(source) }
    : { lead: t("personal.activityLine.eventTimer"), subject: sourceHeadline(source) };
}

function stepEnding(kind: string | undefined): string | undefined {
  return kind === "failed" || kind === "error" || kind === "cancelled" ? t(`personal.activityTerminal.${kind}`) : undefined;
}

/** A Step stopped before its code ran: nothing ran and its work continued, so it is not a failure. */
function interruptedLine(stepSeq: number): ActivityLineParts {
  return { lead: t("personal.activityLine.stepInterrupted", { number: stepNumber(stepSeq) }), meta: t("personal.activityLine.interruptedContinued") };
}

/** What one recorded fact states, on every surface that lists facts. */
export function activityLine(item: ActivityItem): ActivityLineParts {
  switch (item.kind) {
    case "creation": return { lead: t("personal.activityLine.created") };
    case "work_change": return workLine(item);
    case "step": {
      if (item.terminal?.interrupted) return interruptedLine(item.step_seq);
      if (item.terminal?.kind === "failed" || item.terminal?.kind === "error") return { lead: t("personal.activityLine.stepFailed", { number: stepNumber(item.step_seq) }), meta: stepFailureReason(item.terminal.error) };
      const ended = item.terminal == null ? undefined : item.terminal.waiting_for_approval ? t("personal.activityLine.stepWaitingForApproval") : stepEnding(item.terminal.kind) ?? t("personal.activityLine.stepTook", { duration: formatSpan(Math.max(0, item.terminal.recorded_at - item.recorded_at)) });
      return { lead: t("personal.stepNumber", { number: stepNumber(item.step_seq) }), ...(item.intent_summary == null ? {} : { subject: t("failure.agentNote", { note: item.intent_summary }) }), ...(ended === undefined ? {} : { meta: ended }) };
    }
    case "step_outcome": return item.terminal.interrupted ? interruptedLine(item.step_seq) : { lead: t(item.terminal.kind === "cancelled" ? "personal.activityLine.stepStopped" : "personal.activityLine.stepFailed", { number: stepNumber(item.step_seq) }), ...(item.terminal.kind === "cancelled" ? {} : { meta: stepFailureReason(item.terminal.error) }) };
    case "goal_returned": return {
      lead: t("personal.activityLine.finished"),
      subject: item.run_title,
      after: ` · ${item.result_count > 0 ? t("personal.activityLine.resultCount", { count: item.result_count }) : t(`personal.activityLine.trigger.${item.trigger}`)}`,
    };
    case "result_submission": return { lead: t("personal.activityLine.delivered"), subject: item.title, meta: t("personal.resultVersion", { version: item.version }) };
    case "interaction_request": {
      const handling = requestHandlingMeta(item.current_handling);
      return item.permissions.length
        ? { lead: t("personal.activityLine.askedToAllow"), ...permissionPresentation(item.permissions), meta: handling }
        : { lead: t("personal.activityLine.asked"), subject: approvalTitle(item.title, item.permissions), meta: handling };
    }
    case "interaction_response": return responseLine(item);
    case "event_fired": {
      const spawn = item.spawn;
      if (spawn != null) {
        const detail = [
          t("personal.scheduledShell.attempted", { count: spawn.attempted_count }),
          t("personal.scheduledShell.executing", { duration: formatSpan(spawn.executing_seconds) }),
          t("personal.scheduledShell.modelCalls", { count: spawn.model_calls }),
        ];
        if (spawn.coalesced_count > 0) detail.push(t("personal.scheduledShell.coalesced", { count: spawn.coalesced_count }));
        if (spawn.pause_reason != null) detail.push(t(`personal.scheduledShell.hold.${spawn.pause_reason}`));
        const status = t(`personal.scheduledShell.status.${spawn.latest_status}`);
        return {
          lead: t("personal.scheduledShell.title"),
          ...(spawn.subscription_name == null ? {} : { subject: spawn.subscription_name }),
          after: ` · ${t("personal.scheduledShell.firings", { count: spawn.occurrence_count })} · ${status}`,
          meta: detail.join(" · "),
        };
      }
      if (item.action_kind === "spawn") {
        return { ...eventSubject(item.source, item.source_kind), after: t("personal.scheduledShell.firing") };
      }
      return { ...eventSubject(item.source, item.source_kind), after: t(item.action_kind === "code" ? "personal.activityLine.eventRanCode" : "personal.activityLine.eventWoke") };
    }
    case "event_source_rejected": return { ...eventSubject(item.source, item.source_kind), after: t("personal.activityLine.eventRefused") };
  }
}

export function ActivityLine({ item }: { item: ActivityItem }) {
  return <ActivityParts parts={activityLine(item)} />;
}

export function ActivityParts({ parts: { lead, subject, after, meta } }: { parts: ActivityLineParts }) {
  return <span className="activity-line"><span className="activity-line-text">{lead}{subject === undefined ? null : <> <strong>{subject}</strong></>}{after}</span>{meta === undefined ? null : <Text as="small" role="metadata" className="activity-line-meta">{meta}</Text>}</span>;
}

/** Recorded package identity and the original reason, wrapped rather than clipped into the primary line. */
export function ActivityTechnicalDetails({ details }: { details: readonly ActivityDetail[] }) {
  if (details.length === 0) return null;
  return <Grid as="dl" columns="implicit" gap="tight" className="activity-recorded-details">{details.map(detail => <div key={`${detail.label}\0${detail.value}`}><dt>{detail.label}</dt><dd>{detail.value}</dd></div>)}</Grid>;
}
