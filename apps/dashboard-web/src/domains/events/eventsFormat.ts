import type {
  DashboardEventActivityListResponseOutput,
  OperationOutcome,
  DashboardContextEventOutput,
} from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n/t";
import { formatAbsoluteInstant as formatTimestamp } from "@/primitives/timeFormat";
import type { StatusTone } from "@/primitives/StatusDot";
import type { DashboardContextContinuationViewOutput } from "@/generated/ui/schemas";

// `formatTimestamp` used to be its own implementation here — the guard only
// checked `null`, not `<= 0` or non-finite, and it never showed a year. It is
// now a re-export of the single cross-domain authority in
// `primitives/timeFormat.ts`, shared with the workbench and chat domains.
// Imported under its local name because the event fire and timeline callers
// use that name.
export { formatTimestamp };

type EventSource = DashboardContextContinuationViewOutput["source"] | DashboardContextEventOutput["source"];
type EventAction = DashboardContextEventOutput["action"];

/**
 * What `describeSource`/`describeAction`/`describeRule` below actually read
 * off a subscription: its rule's own source and action, plus the one instant
 * `describeSource`'s Timer branch states alongside them. A structural type
 * rather than `DashboardContextEventOutput` itself, so a caller with a narrower recorded shape
 * carrying only these fields can still share this one rule-sentence author
 * instead of composing a second description of the same subscription.
 * `DashboardContextEventOutput` itself still satisfies this type structurally, so every
 * existing caller (`scheduledTimelineFirings`, `WakeConditionsPanel`,
 * `EventFiringDetailContent`) is unaffected.
 */
export type RuleFact = Pick<DashboardContextEventOutput, "action" | "next_fire_at"> & { source: EventSource };
// Exported: the events browser panel's own filter chips narrow on these two
// kind vocabularies directly (`EventsBrowserPanel.tsx`), and this module
// already owns the one place each is derived from the generated union.
export type EventSourceKind = NonNullable<EventSource["kind"]>;
export type EventActionKind = NonNullable<EventAction["kind"]>;

// The generated members carry `kind` as an optional literal, which cannot
// discriminate: `undefined` matches every member. Each member's own required
// field can, and is what these narrow on.
type TimerSource = Extract<EventSource, { schedule: string }>;
type WebhookSource = Extract<EventSource, { endpoint_id: string }>;
type FileSource = Extract<EventSource, { paths: string[] }>;
type MsgAction = Extract<EventAction, { text: string }>;
type CodeAction = Extract<EventAction, { program: string }>;

export type EventActivity = DashboardEventActivityListResponseOutput[number];

/**
 * How one occurrence reads on this surface. Narrower than `OperationOutcome`,
 * which names how an action ended: the surface also has to place an occurrence
 * the source declined, and one whose action has not ended at all. Every count,
 * colour, and filter on the surface is derived from this one classification.
 */
export enum OutcomeClass {
  SUCCEEDED = "succeeded",
  FAILED = "failed",
  REJECTED = "rejected",
  UNSETTLED = "unsettled",
}

const OUTCOME_LABEL_KEY: Readonly<Record<OutcomeClass, TranslationKey>> = Object.freeze({
  [OutcomeClass.SUCCEEDED]: "events.fireTimeline.outcomeSucceeded",
  [OutcomeClass.FAILED]: "events.fireTimeline.outcomeFailed",
  [OutcomeClass.REJECTED]: "events.fireTimeline.outcomeRejected",
  [OutcomeClass.UNSETTLED]: "events.fireTimeline.outcomeUnsettled",
});


export function outcomeLabel(activity: EventActivity): string {
  return t(OUTCOME_LABEL_KEY[outcomeClassOf(activity)]);
}

// `outcome_unknown` is an ending that recorded no terminal result, so it is not
// a success; `cancelled` ended by request rather than by fault, so it is not a
// failure either — it settles nothing a reader would triage.
const OUTCOME_CLASS: Readonly<Record<OperationOutcome, OutcomeClass>> = Object.freeze({
  succeeded: OutcomeClass.SUCCEEDED,
  failed: OutcomeClass.FAILED,
  timed_out: OutcomeClass.FAILED,
  outcome_unknown: OutcomeClass.FAILED,
  cancelled: OutcomeClass.UNSETTLED,
});

/**
 * The one classification of an activity item. `kind` cannot discriminate the
 * generated union — it carries a default, so it is optional on every member and
 * `undefined` matches all of them. `rejection` is required on exactly one
 * member and therefore can.
 */
export function outcomeClassOf(activity: EventActivity): OutcomeClass {
  if ("rejection" in activity) {
    return OutcomeClass.REJECTED;
  }
  // A null outcome means the action has not ended. Counting it as either an
  // ending would state a result the projection never recorded.
  if (activity.outcome == null) {
    return OutcomeClass.UNSETTLED;
  }
  return OUTCOME_CLASS[activity.outcome];
}

/**
 * One fact about a rule that the row had no room for. `verbatim` marks a value
 * the reader reads as machine text — a URL, a cron expression, a program — and
 * which must therefore keep its own spacing and line breaks.
 */
export type SummaryField = Readonly<{
  label: string;
  value: string;
  verbatim: boolean;
}>;

/**
 * One half of a rule, said twice at two lengths. `headline` is what the row
 * shows and is always short enough for one; `detail` is the same knowledge
 * unabridged, for the expansion. Nothing is only in the headline.
 */
export type RuleSide = Readonly<{
  kind: string;
  headline: string;
  detail: readonly SummaryField[];
}>;

// Long enough for a sentence or a URL, short enough that a row stays one line
// at the narrowest width the surface supports.
const HEADLINE_LIMIT = 120;
// Beyond this a list of paths stops being readable as a list and becomes a
// wall; the rest is stated as a count and listed in full in the detail.
const HEADLINE_PATHS = 3;

const HOUR_SECONDS = 3600;
const MINUTE_SECONDS = 60;

/**
 * One elapsed interval in whole hours, minutes or seconds, worded by the
 * catalog so it reads inside the locale's sentence ("Every 45 seconds",
 * "每 45 秒"). A whole number of hours stays in hours, including 24 and 168;
 * it is not a calendar day or a fixed time of day. Exact seconds stay in the
 * source record.
 */
export function formatInterval(seconds: number): string {
  const unit = seconds !== 0 && seconds % HOUR_SECONDS === 0
    ? "hours"
    : seconds !== 0 && seconds % MINUTE_SECONDS === 0
      ? "minutes"
      : "seconds";
  const count = unit === "hours" ? seconds / HOUR_SECONDS : unit === "minutes" ? seconds / MINUTE_SECONDS : seconds;
  return t(`events.interval.${unit}`, { count });
}

/**
 * The first line of `value`, shortened to fit a row. Truncation is marked, so a
 * reader can tell a clipped value from a short one and knows to open the row.
 */
function clampToHeadline(value: string): string {
  const firstLine = value.split("\n", 1)[0] ?? "";
  const trimmed = firstLine.trim();
  const clipped = trimmed.length > HEADLINE_LIMIT || trimmed !== value.trim();
  if (!clipped) {
    return trimmed;
  }
  return `${trimmed.slice(0, HEADLINE_LIMIT).trimEnd()}…`;
}

const SOURCE_KIND_KEY: Readonly<Record<EventSourceKind, TranslationKey>> =
  Object.freeze({
    timer: "events.sourceKind.timer",
    webhook: "events.sourceKind.webhook",
    file: "events.sourceKind.file",
    work_item: "events.sourceKind.workItem",
  });

const ACTION_KIND_KEY: Readonly<Record<EventActionKind, TranslationKey>> =
  Object.freeze({
    msg: "events.actionKind.msg",
    code: "events.actionKind.code",
    spawn: "events.actionKind.spawn",
  });

export function sourceKindLabel(kind: EventSourceKind): string {
  return t(SOURCE_KIND_KEY[kind]);
}

const SUBSCRIPTION_STATUS_KEY: Readonly<Record<DashboardContextEventOutput["status"], TranslationKey>> =
  Object.freeze({
    active: "events.subscriptionStatus.active",
    paused: "events.subscriptionStatus.paused",
    exhausted: "events.subscriptionStatus.exhausted",
    cancelled: "events.subscriptionStatus.cancelled",
  });

export function subscriptionStatusLabel(status: DashboardContextEventOutput["status"]): string {
  return t(SUBSCRIPTION_STATUS_KEY[status]);
}

/**
 * The single authority mapping a subscription's own status to the shared
 * `StatusDot`/`StatusTone` vocabulary (`primitives/StatusDot.tsx`) — every
 * surface that marks a subscription's status (the Work Plan list, the
 * `event_subscription` detail) reads this rather than restating the mapping.
 */
export const SUBSCRIPTION_STATUS_TONE: Readonly<Record<DashboardContextEventOutput["status"], StatusTone>> =
  Object.freeze({
    active: "active",
    paused: "attention",
    exhausted: "done",
    cancelled: "neutral",
  });

/** What admits the work a settled goal's held firings wait for: Try again, or a message. */
export function heldFiringsPhrase(until: "retry" | "message"): string {
  return until === "retry" ? t("personal.agentLine.firingsHeldRetry") : t("personal.agentLine.firingsHeldMessage");
}

/**
 * A subscription's state as the Automatic runs tab and its detail state it.
 * While the settled goal holds its firings an active one admits no work, so it
 * states the hold and until what, and no next fire.
 */
export function presentedSubscription<T extends { status: DashboardContextEventOutput["status"]; source: EventSource; next_fire_at?: number | null }>(rule: T, heldUntil: "retry" | "message" | null): { tone: StatusTone; label: string; rule: T } {
  if (heldUntil === null || rule.status !== "active") {
    const label = rule.status === "exhausted" && "work_item_id" in rule.source
      ? t("events.subscriptionStatus.oneShotFired")
      : subscriptionStatusLabel(rule.status);
    return { tone: SUBSCRIPTION_STATUS_TONE[rule.status], label, rule };
  }
  return { tone: "wait", label: heldFiringsPhrase(heldUntil), rule: { ...rule, next_fire_at: null } };
}

function timerSide(source: TimerSource, nextFireAt: number | null | undefined): RuleSide {
  const kind = sourceKindLabel("timer");
  if (source.schedule === "every") {
    const interval = formatInterval(source.seconds);
    // A one-shot relative timer is wire-visible as `every` with
    // `max_fires === 1` -- there is no separate `after` schedule value.
    // The user-facing distinction is still worth keeping; it is read from
    // `max_fires` instead of from a dedicated wire value.
    if (source.max_fires === 1) {
      return {
        kind,
        headline: t("events.source.after", { delay: interval }),
        detail: [
          { label: t("events.source.delayLabel"), value: interval, verbatim: false },
        ],
      };
    }
    return {
      kind,
      headline: t("events.source.every", { interval }),
      detail: [
        { label: t("events.source.intervalLabel"), value: interval, verbatim: false },
        ...fireLimitDetail(source.max_fires),
      ],
    };
  }
  if (source.schedule === "cron" && source.cron_expr != null) {
    return {
      kind,
      headline:
        nextFireAt == null
          ? t("events.source.cronScheduled")
          : t("events.source.cronNext", { at: formatTimestamp(nextFireAt) }),
      detail: [
        {
          label: t("events.source.cronLabel"),
          value: source.cron_expr,
          verbatim: true,
        },
        ...(source.timezone_name == null
          ? []
          : [
              {
                label: t("events.source.timezoneLabel"),
                value: source.timezone_name,
                verbatim: false,
              },
            ]),
        ...fireLimitDetail(source.max_fires),
      ],
    };
  }
  if (source.schedule === "at" && source.fire_at != null) {
    const at = formatTimestamp(source.fire_at);
    return {
      kind,
      headline: t("events.source.at", { at }),
      detail: [
        { label: t("events.source.fireAtLabel"), value: at, verbatim: false },
      ],
    };
  }
  // A schedule whose own field is absent describes nothing. One statement of
  // that, rather than a per-kind sentence that reads like a working rule.
  return { kind, headline: t("events.source.unscheduled"), detail: [] };
}

function fireLimitDetail(maxFires: number): readonly SummaryField[] {
  return [
    {
      label: t("events.source.fireLimitLabel"),
      value: String(maxFires),
      verbatim: false,
    },
  ];
}

function webhookSide(source: WebhookSource): RuleSide {
  const condition = source.condition?.expression ?? "";
  return {
    kind: sourceKindLabel("webhook"),
    headline: clampToHeadline("ingress_url" in source ? source.ingress_url : source.endpoint_id),
    detail: [
      {
        label: t("personal.endpoint"),
        value: "ingress_url" in source ? source.ingress_url : source.endpoint_id,
        verbatim: true,
      },
      // A rule nobody narrowed has no condition, which is not the same as an
      // empty one; the detail says nothing rather than showing a blank row.
      ...(condition === ""
        ? []
        : [
            {
              label: t("events.source.conditionLabel"),
              value: condition,
              verbatim: true,
            },
          ]),
    ],
  };
}

/**
 * A file source's patterns as the person reads them: under the directory the
 * source names, when it names one, so a watch of a folder the person chose says
 * which folder rather than only `*`.
 */
export function watchedPaths(source: { paths: readonly string[]; directory?: string | null }): string[] {
  const directory = source.directory?.replace(/\/+$/, "");
  return source.paths.map(path => (directory ? `${directory}/${path}` : path));
}

function fileSide(source: FileSource): RuleSide {
  const changes = source.changes.join(", ");
  const watched = watchedPaths(source);
  const shown = watched.slice(0, HEADLINE_PATHS);
  const remaining = watched.length - shown.length;
  const paths =
    remaining <= 0
      ? shown.join(", ")
      : `${shown.join(", ")}, ${t("events.source.morePaths", { count: remaining })}`;
  return {
    kind: sourceKindLabel("file"),
    headline: clampToHeadline(t("events.source.fileHeadline", { paths, changes })),
    detail: [
      {
        label: t("events.source.pathsLabel"),
        value: watched.join("\n"),
        verbatim: true,
      },
      { label: t("events.source.changesLabel"), value: changes, verbatim: false },
      {
        label: t("events.source.subdirectoriesLabel"),
        value: source.recursive
          ? t("events.source.subdirectoriesIncluded")
          : t("events.source.subdirectoriesExcluded"),
        verbatim: false,
      },
    ],
  };
}

/**
 * The same side with every fact the headline already stated dropped from its
 * detail. The row states the headline; an expansion that repeats it verbatim
 * makes the reader read one fact twice to discover the second copy adds
 * nothing. Only exact equality is dropped — a headline that embeds a value in a
 * sentence has not stated that value on its own terms.
 */
function withoutRestatedDetail(side: RuleSide): RuleSide {
  return {
    ...side,
    detail: side.detail.filter((field) => field.value !== side.headline),
  };
}

/**
 * What fires this rule, in its own terms. Two rows differ here whenever their
 * sources differ, which a per-kind sentence could never do.
 */

/**
 * Which member of the source union `source` is, discriminated the same way
 * `describeSource` below already has to: by each member's own required
 * field, never by `kind` — `kind` carries a per-member default and is
 * therefore optional on every member, so `undefined` would otherwise match
 * all three. Exported so a filter chip (`EventsBrowserPanel.tsx`) reads the
 * same answer this module's own renderer does, rather than trusting the
 * possibly-absent `kind` field a second time.
 */
export function sourceKindOf(source: EventSource): EventSourceKind {
  if ("endpoint_id" in source) {
    return "webhook";
  }
  if ("paths" in source) {
    return "file";
  }
  return "work_item_id" in source ? "work_item" : "timer";
}

export function describeSource(event: Pick<RuleFact, "source" | "next_fire_at">): RuleSide {
  const source: EventSource = event.source;
  if ("endpoint_id" in source) {
    return withoutRestatedDetail(webhookSide(source));
  }
  if ("paths" in source) {
    return withoutRestatedDetail(fileSide(source));
  }
  if ("work_item_id" in source) {
    const kind = sourceKindLabel("work_item");
    return { kind, headline: t("events.source.workItemEnds", { id: source.work_item_id }), detail: [] };
  }
  return withoutRestatedDetail(timerSide(source, event.next_fire_at));
}

/**
 * What the rule does when it fires, in its own terms: the message it sends, the
 * program it starts.
 */
export function describeAction(event: RuleFact): RuleSide {
  const action: EventAction = event.action;
  if ("text" in action) {
    return withoutRestatedDetail(messageSide(action));
  }
  if ("program" in action) {
    return withoutRestatedDetail(codeSide(action));
  }
  const kind = t(ACTION_KIND_KEY.spawn);
  return { kind, headline: kind, detail: [] };
}

function messageSide(action: MsgAction): RuleSide {
  return {
    kind: t(ACTION_KIND_KEY.msg),
    headline: t("events.action.messageHeadline", {
      text: clampToHeadline(action.text),
    }),
    detail: [
      { label: t("events.action.textLabel"), value: action.text, verbatim: false },
    ],
  };
}

function codeSide(action: CodeAction): RuleSide {
  const detail: SummaryField[] = [
    {
      label: t("events.action.resourceNameLabel"),
      value: action.name,
      verbatim: false,
    },
    ...(action.arguments_excerpt == null
      ? []
      : [
          {
            label: t("events.action.argumentsLabel"),
            value: action.arguments_excerpt,
            verbatim: true,
          },
        ]),
  ];
  return {
    kind: t(ACTION_KIND_KEY.code),
    headline: clampToHeadline(action.program),
    detail: [
      ...detail,
      { label: t("events.action.programLabel"), value: action.program, verbatim: true },
    ],
  };
}

export function describeRule(event: RuleFact): string {
  const source = describeSource(event);
  const action = describeAction(event);
  return t("events.timeline.ruleSummary", {
    source: source.kind,
    sourceDetail: source.headline,
    action: action.kind,
    actionDetail: action.headline,
  });
}

/** The short statement of a source when no rule is at hand, as an activity fact has only the source. */
export function sourceHeadline(source: EventSource): string {
  return describeSource({ source, next_fire_at: null }).headline;
}

/** The name recorded on the subscription, or the localized source kind when none was. */
export function triggerTitle(rule: { name?: string | null; source: EventSource }): string {
  const recorded = rule.name?.trim() ?? "";
  return recorded === "" ? sourceKindLabel(sourceKindOf(rule.source)) : recorded;
}

/**
 * An absolute timer's schedule sentence already names its instant. Interval
 * and cron sentences do not, so their next fire stays a separate fact.
 */
function scheduleStatesItsInstant(source: EventSource): boolean {
  return "schedule" in source && source.schedule === "at" && source.fire_at != null;
}

/**
 * The schedule a person can check: the human sentence, a cron zone when the
 * source names one, and the next fire when the schedule sentence does not
 * already name that instant.
 */
export function triggerScheduleFacts(rule: { source: EventSource; next_fire_at?: number | null }): {
  schedule: string;
  timezone: string | null;
  next: string | null;
  nextAt: string | null;
} {
  const nextAt = rule.next_fire_at ?? null;
  const described = describeSource({ source: rule.source, next_fire_at: nextAt });
  const cron = "schedule" in rule.source && rule.source.schedule === "cron";
  const schedule = cron ? t("events.source.cronScheduled") : described.headline;
  const zone = cron && "timezone_name" in rule.source ? rule.source.timezone_name : null;
  const timezone = typeof zone === "string" && zone !== "" ? zone : null;
  const next = nextAt == null || scheduleStatesItsInstant(rule.source)
    ? null
    : t("events.overview.nextFireAt", { at: formatTimestamp(nextAt) });
  return { schedule, timezone, next, nextAt: next === null || nextAt === null ? null : formatTimestamp(nextAt) };
}

export function triggerScheduleLine(rule: { source: EventSource; next_fire_at?: number | null }): string {
  const facts = triggerScheduleFacts(rule);
  return [
    facts.schedule,
    ...(facts.timezone == null ? [] : [t("events.detail.inZone", { name: facts.timezone })]),
    ...(facts.next == null ? [] : [facts.next]),
  ].join(" · ");
}

const SOURCE_RUNTIME_LABEL: Readonly<Record<DashboardContextEventOutput["source_runtime"], TranslationKey>> = Object.freeze({
  ready: "personal.sourceRuntime.ready",
  starting: "personal.sourceRuntime.starting",
  failed: "personal.sourceRuntime.failed",
  unavailable: "personal.sourceRuntime.unavailable",
});

/**
 * The source readiness a person should see beside an active rule. Starting and
 * unavailable are not asked of a stopped or exhausted rule. A failed source
 * stays visible, and none of these labels is an action outcome.
 */
export function sourceReadinessNote(rule: {
  status?: DashboardContextEventOutput["status"];
  source_runtime?: DashboardContextEventOutput["source_runtime"] | null;
}): string | null {
  const runtime = rule.source_runtime;
  if (runtime == null || runtime === "ready") return null;
  if (runtime !== "failed" && rule.status !== "active") return null;
  return t(SOURCE_RUNTIME_LABEL[runtime]);
}

/**
 * How many times this subscription has fired. Zero is "not yet", never both a
 * zero count and that sentence. `source: false` leaves readiness to the caller
 * that already shows it.
 */
export function triggerExecutionSummary(
  rule: {
    fire_count: number;
    last_fired_at?: number | null;
    status?: DashboardContextEventOutput["status"];
    source_runtime?: DashboardContextEventOutput["source_runtime"] | null;
  },
  options?: { source?: boolean },
): string {
  const executed = rule.fire_count === 0
    ? t("personal.eventNeverFired")
    : [
        t("personal.eventFireCount", { count: rule.fire_count }),
        ...(rule.last_fired_at == null ? [] : [t("personal.eventLastFire", { at: formatTimestamp(rule.last_fired_at) })]),
      ].join(" · ");
  if (options?.source === false) return executed;
  const readiness = sourceReadinessNote(rule);
  return readiness == null ? executed : `${executed} · ${readiness}`;
}

/**
 * A spawn rule's latest run and, while it is paused, why. A run that ended with
 * its command's exit status states that status; any other ending states the
 * outcome. A rule that never ran a command states nothing here.
 */
const RUN_OUTCOME_KEY: Readonly<Record<OperationOutcome, TranslationKey>> = Object.freeze({
  succeeded: "events.lastRun.outcome.succeeded",
  failed: "events.lastRun.outcome.failed",
  timed_out: "events.lastRun.outcome.timed_out",
  cancelled: "events.lastRun.outcome.cancelled",
  outcome_unknown: "events.lastRun.outcome.outcome_unknown",
});

const PAUSE_REASON_KEY: Readonly<Record<NonNullable<DashboardContextEventOutput["pause_reason"]>, TranslationKey>> = Object.freeze({
  consecutive_failures: "events.pauseReason.consecutive_failures",
  outcome_unknown: "events.pauseReason.outcome_unknown",
  no_progress: "events.pauseReason.no_progress",
});

export function lastRunSummary(rule: {
  last_run?: DashboardContextEventOutput["last_run"];
  pause_reason?: DashboardContextEventOutput["pause_reason"];
}): string | null {
  const run = rule.last_run;
  const facts: string[] = [];
  if (run != null) {
    const at = formatTimestamp(run.fired_at);
    if (run.outcome == null) facts.push(t("events.lastRun.running", { at }));
    else if (run.outcome === "succeeded" && run.exit_code != null) facts.push(t("events.lastRun.exited", { at, code: run.exit_code }));
    else facts.push(t("events.lastRun.ended", { at, outcome: t(RUN_OUTCOME_KEY[run.outcome]) }));
  }
  if (rule.pause_reason != null) facts.push(t(PAUSE_REASON_KEY[rule.pause_reason]));
  return facts.length === 0 ? null : facts.join(" · ");
}

const ACTION_BODY_LIMIT = 120;

/** The registered action once. A long or multiline body can collapse visually; the string is not copied. */
export function actionBody(action: EventAction): {
  text: string;
  code: boolean;
  collapses: boolean;
  facts: readonly SummaryField[];
} {
  if (action.kind === "spawn") {
    return { text: t(ACTION_KIND_KEY.spawn), code: false, collapses: false, facts: [] };
  }
  const code = "program" in action;
  const text = code ? action.program : action.text;
  const side = code ? codeSide(action) : messageSide(action);
  const omitted = new Set<string>([t("events.action.textLabel"), t("events.action.programLabel")]);
  return {
    text,
    code,
    collapses: text.length > ACTION_BODY_LIMIT || text.includes("\n"),
    facts: side.detail.filter((field) => !omitted.has(field.label)),
  };
}

function exactElapsedField(source: EventSource, field: SummaryField): SummaryField {
  if (!("seconds" in source) || typeof source.seconds !== "number") return field;
  if (field.label !== t("events.source.intervalLabel") && field.label !== t("events.source.delayLabel")) return field;
  return {
    ...field,
    label: t(field.label === t("events.source.delayLabel") ? "events.detail.rawDelay" : "events.detail.rawInterval"),
    value: String(source.seconds),
    verbatim: true,
  };
}

/** Identifiers and the source-parameter catalog. Interval values keep their exact seconds. */
export function sourceRecordFields(rule: {
  event_id: string;
  registered_at: number;
  source_runtime: DashboardContextEventOutput["source_runtime"];
  source: EventSource;
}): SummaryField[] {
  const described = describeSource({ source: rule.source, next_fire_at: null });
  const parameters = described.detail.map((field) => exactElapsedField(rule.source, field));
  const elapsed = "seconds" in rule.source && typeof rule.source.seconds === "number"
    && !parameters.some((field) => field.label === t("events.detail.rawInterval") || field.label === t("events.detail.rawDelay"))
    ? [{
        label: "max_fires" in rule.source && rule.source.max_fires === 1 ? t("events.detail.rawDelay") : t("events.detail.rawInterval"),
        value: String(rule.source.seconds),
        verbatim: true,
      }]
    : [];
  return [
    { label: t("events.detail.eventId"), value: rule.event_id, verbatim: true },
    { label: t("events.detail.registeredAt"), value: formatTimestamp(rule.registered_at), verbatim: false },
    ...parameters,
    ...elapsed,
    { label: t("events.detail.sourceRuntime"), value: t(SOURCE_RUNTIME_LABEL[rule.source_runtime]), verbatim: false },
  ];
}
