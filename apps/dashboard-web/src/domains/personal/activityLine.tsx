import { Grid, Text } from "@/primitives/StyleUtilities";
import { codeRunFailureReason } from "@/infra/platform/failurePresentation";
import type { DashboardWorkActivityPageOutput, PermissionRequirementOutput } from "@/generated/ui/schemas";
import { commandTotals, sourceHeadline, sourceKindLabel, type EventSourceKind } from "@/domains/events/eventsFormat";
import { formatSpan } from "@/primitives/span";
import { pluginFacts } from "@/infra/i18n/pluginRequest";
import { approvalTitle, permissionsObject } from "@/infra/i18n/systemLabels";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { codeRunNumber } from "@/infra/codeRunNumber";

export type ActivityItem = DashboardWorkActivityPageOutput["items"][number];

export function activityIdentity(item: ActivityItem): string {
  return JSON.stringify([item.context_id, item.message_id]);
}

type WorkChange = Extract<ActivityItem, { kind: "work_change" }>;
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

function workLine(item: WorkChange): ActivityLineParts {
  const subject = item.goal ?? t("personal.activityLine.unknownItem");
  switch (item.message_name) {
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

function eventSubject(source: EventFact["source"], kind: EventSourceKind | null): { lead: string; subject?: string } {
  if (kind === null) return { lead: t("personal.activityLine.eventUnknown") };
  if (source == null) return { lead: t("personal.activityLine.eventFrom"), subject: sourceKindLabel(kind) };
  return "paths" in source
    ? { lead: t("personal.activityLine.eventFile"), subject: fileNames(source) }
    : { lead: t("personal.activityLine.eventTimer"), subject: sourceHeadline(source) };
}

type UnreadableRecord = NonNullable<NonNullable<Extract<ActivityItem, { kind: "code_run" }>["terminal"]>["unreadable"]>;

/** The damaged stored record of a trigger that Perdura told the Agent of; no code of the Agent failed. */
function damageLine(record: UnreadableRecord, trigger: string | null | undefined): ActivityLineParts {
  const lead = record.kind === "subscription" ? "personal.activityLine.triggerDamaged"
    : record.kind === "event_action" ? "personal.activityLine.triggerFunctionDamaged" : "personal.activityLine.triggerFiringDamaged";
  return { lead: t(lead), meta: [...(trigger == null ? [] : [trigger]), `${record.kind} ${record.key}`].join(" · ") };
}

/** What a CodeRun that settled did: its title when it finished, its recorded cause when it failed. */
function codeRunLine(item: Extract<ActivityItem, { kind: "code_run" | "code_run_outcome" }>): ActivityLineParts {
  const number = codeRunNumber(item.number);
  const terminal = item.terminal ?? null;
  if (terminal?.unreadable != null) return damageLine(terminal.unreadable, item.title);
  switch (terminal?.status) {
    case "failed": return { lead: t("personal.activityLine.codeRunFailed", { number }), meta: codeRunFailureReason(terminal.error) };
    case "interrupted": return { lead: t("personal.activityLine.codeRunInterrupted", { number }), ...(terminal.error?.summary == null ? {} : { meta: terminal.error.summary }) };
    case "unreadable": return { lead: t("personal.activityLine.codeRunUnreadable", { number }), ...(terminal.error?.summary == null ? {} : { meta: terminal.error.summary }) };
    case "cancelled": return { lead: t("personal.activityLine.codeRunStopped", { number }) };
  }
  const ended = terminal === null ? undefined : terminal.waiting_for_approval ? t("personal.activityLine.codeRunWaitingForApproval") : t("personal.activityLine.codeRunTook", { duration: formatSpan(Math.max(0, terminal.recorded_at - item.recorded_at)) });
  return { lead: t("personal.codeRunNumber", { number }), ...(item.title == null ? {} : { subject: item.title }), ...(ended === undefined ? {} : { meta: ended }) };
}

/** What one recorded fact states, on every surface that lists facts. */
export function activityLine(item: ActivityItem): ActivityLineParts {
  switch (item.kind) {
    case "creation": return { lead: t("personal.activityLine.created") };
    case "work_change": return workLine(item);
    case "code_run":
    case "code_run_outcome": return codeRunLine(item);
    case "inference_returned": return {
      lead: t("personal.activityLine.finished"),
      subject: item.inference_title,
      after: ` · ${item.result_count > 0 ? t("personal.activityLine.resultCount", { count: item.result_count }) : t(`personal.activityLine.trigger.${item.trigger}`)}`,
    };
    case "result_submission": return { lead: t("personal.activityLine.delivered"), subject: item.title, meta: t("personal.resultVersion", { version: item.version }) };
    case "interaction_request": {
      const handling = item.current_handling === "delivery_failed" && item.possibly_delivered ? t("personal.briefing.handling.delivery_unconfirmed") : requestHandlingMeta(item.current_handling);
      return item.permissions.length
        ? { lead: t("personal.activityLine.askedToAllow"), ...permissionPresentation(item.permissions), meta: handling }
        : { lead: t("personal.activityLine.asked"), subject: approvalTitle(item.title, item.permissions), meta: handling };
    }
    case "interaction_response": return responseLine(item);
    case "event_fired": {
      if (item.command_summary != null) {
        return { ...eventSubject(item.source, item.source_kind), after: ` · ${commandTotals(item.command_summary)}` };
      }
      return { ...eventSubject(item.source, item.source_kind), after: t(item.action_kind === "code" ? "personal.activityLine.eventRanCode" : "personal.activityLine.eventWoke") };
    }
    case "event_source_rejected": return { ...eventSubject(item.source, item.source_kind), after: t("personal.activityLine.eventRefused") };
  }
}

export function ActivityParts({ parts: { lead, subject, after, meta } }: { parts: ActivityLineParts }) {
  return <span className="activity-line"><span className="activity-line-text">{lead}{subject === undefined ? null : <> <strong>{subject}</strong></>}{after}</span>{meta === undefined ? null : <Text as="small" role="metadata" className="activity-line-meta">{meta}</Text>}</span>;
}

/** Recorded package identity and the original reason, wrapped rather than clipped into the primary line. */
export function ActivityTechnicalDetails({ details }: { details: readonly ActivityDetail[] }) {
  if (details.length === 0) return null;
  return <Grid as="dl" columns="implicit" gap="tight" className="activity-recorded-details">{details.map(detail => <div key={`${detail.label}\0${detail.value}`}><dt>{detail.label}</dt><dd>{detail.value}</dd></div>)}</Grid>;
}
