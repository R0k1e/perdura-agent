import { describeSource, watchedPaths } from "@/domains/events/eventsFormat";
import type {
  DashboardContextProgressViewOutput,
  DashboardContextWorkItemViewOutput,
  DashboardRunStepDetailViewOutput,
  DashboardRunSummaryViewOutput,
  RunPhase,
} from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { StatusTone } from "@/primitives/StatusDot";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import type { PageHeadStatus } from "@/shell/PageHead";
import { formatSpan } from "@/primitives/span";
import { ModelFailureStatement } from "@/infra/platform/failurePresentation";

// Every status line below is a fixed template over recorded fields: a phase
// word, and as its reason the recorded field that explains it. Nothing here
// writes a sentence the backend did not record.

const RUN_TONE: Readonly<Record<RunPhase, StatusTone>> = {
  queued: "neutral", running: "active", pausing: "wait", paused: "wait", cancelling: "wait", waiting: "wait",
  succeeded: "done", failed: "danger", cancelled: "neutral",
};

const LIVE_RUN_PHASES: ReadonlySet<RunPhase> = new Set(["queued", "running", "pausing", "cancelling"]);

export function runTone(phase: RunPhase): StatusTone {
  return RUN_TONE[phase];
}

export function isLiveRun(run: Pick<DashboardRunSummaryViewOutput, "phase">): boolean {
  return LIVE_RUN_PHASES.has(run.phase);
}

/** The newest Run first, by admission. */
export function runsNewestFirst(runs: readonly DashboardRunSummaryViewOutput[]): DashboardRunSummaryViewOutput[] {
  return [...runs].sort((left, right) => right.admitted_at - left.admitted_at);
}

/** The failure text a Run recorded, verbatim. */
export function RecordedFailure({ text }: { text: string }) {
  return <code className="recorded-failure">{text}</code>;
}

type WaitSources = readonly DashboardContextProgressViewOutput["continuation_conditions"][number][];

/** The Event subscriptions the Agent registered. The runtime's own watchers of instruction files are not among them. */
function agentSubscriptions(conditions: WaitSources) {
  return conditions.filter(condition => !condition.event_id.startsWith("event:instructions:"));
}

function timerWaitPhrase(nextAt: number | null): string {
  return nextAt === null ? t("personal.waitingForTimer") : t("personal.waitingForTimerAt", { at: formatAbsoluteInstant(nextAt) });
}

/** Resolve an item’s own wait sources. A Context with no item wait can still be kept open by its subscriptions. */
export function recordedWait(progress: { continuation_conditions: WaitSources; work_items: DashboardContextProgressViewOutput["work_items"] }, item?: Pick<DashboardContextWorkItemViewOutput, "wait">): { subject: string | null; kind: "deadline" | "message" | "operation" | null; deadlineAt: number | null; timerPhrase: string | null } {
  const wait = (item === undefined ? progress.work_items.find(candidate => candidate.wait !== null) : item)?.wait?.wait;
  const watched = agentSubscriptions(progress.continuation_conditions);
  const awaited = wait?.kind === "message" ? watched.filter(condition => wait.matches.some(match => match.cel_condition?.expression.match(/"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/g)?.some(literal => literal === JSON.stringify(condition.event_id) || literal === `'${condition.event_id.replaceAll("\\", "\\\\").replaceAll("'", "\\'")}'`))) : [];
  const sources = item === undefined && wait === undefined ? watched : awaited;
  const timers = sources.filter(condition => condition.source.kind === "timer");
  const nextTimes = timers.flatMap(timer => timer.next_fire_at === null ? [] : [timer.next_fire_at]);
  const timer = wait?.kind === "deadline" ? timerWaitPhrase(wait.due_at)
    : timers.length > 0 ? timerWaitPhrase(nextTimes.length === 0 ? null : Math.min(...nextTimes)) : null;
  const subjects = sources.flatMap(condition => condition.source.kind === "timer" ? [] :
    ["paths" in condition.source ? watchedPaths(condition.source).join(", ") : describeSource(condition).headline]);
  const subject = subjects.length > 0 ? subjects.join(" · ") : null;
  return {
    subject, kind: wait?.kind ?? null,
    deadlineAt: wait === undefined || wait.kind === "deadline" ? null : wait.deadline_at,
    timerPhrase: timer === null || subject === null ? timer : `${timer} · ${t("personal.waitingFor", { subject })}`,
  };
}

// A Run that continues from an answer is named after the answer's intent, which says nothing about the work.
export const ANSWER_INTENTS: ReadonlySet<string> = new Set(["approval", "confirmation", "collect_input", "collect_secret", "choose_one", "choose_many"]);

/**
 * A Run's state and why: the failure it recorded, else its wait reason, else
 * how long it took and how many Steps it recorded once it settled.
 */
export function runStatus(run: DashboardRunSummaryViewOutput, stepCount: number): PageHeadStatus {
  const word = t(`personal.runPhase.${run.phase}`);
  const tone = runTone(run.phase);
  if (run.model_failure != null) return { tone, word, reason: <ModelFailureStatement failure={run.model_failure} /> };
  if (run.failure != null) return { tone, word, reason: <RecordedFailure text={run.failure} /> };
  if (run.wait_reason != null) return { tone, word, reason: run.wait_reason === "approval_pending" ? t("personal.runWaitReason.approvalPending") : run.wait_reason };
  if (run.started_at != null && run.settled_at != null) return { tone, word, reason: t("personal.pageStatus.runSettled", { duration: formatSpan(Math.max(0, run.settled_at - run.started_at)), count: stepCount }) };
  return { tone, word };
}

/**
 * A Step's state: a recorded terminal error names the failing line — the line
 * after the executed boundary — and shows the recorded error text verbatim.
 */
export function stepStatus(detail: Pick<DashboardRunStepDetailViewOutput, "status" | "terminal_error">): PageHeadStatus {
  const error = detail.terminal_error;
  // A return not taken is the expected partial state, not a failure: the
  // Agent reads the Step's result and continues.
  if (detail.status === "partial") return { tone: "neutral", word: t("personal.stepPhase.partial") };
  // Stopped before its code began: nothing ran and the work continued.
  if (detail.status === "interrupted") return { tone: "neutral", word: t("personal.stepPhase.interrupted"), reason: t("workbench.stepDialog.interruptedBeforeCode") };
  if (error != null) {
    return {
      tone: "danger",
      word: error.executed_line_count == null ? t(`personal.stepPhase.${detail.status === "error" ? "error" : "failed"}`) : t("personal.pageStatus.failedAtLine", { line: error.executed_line_count + 1 }),
      reason: error.model_failure == null ? <RecordedFailure text={error.summary} /> : <ModelFailureStatement failure={error.model_failure} />,
    };
  }
  const tone: StatusTone = detail.status === "active" ? "active" : detail.status === "completed" ? "done" : "danger";
  return { tone, word: t(`personal.stepPhase.${detail.status}`) };
}

type PlanItem = Pick<DashboardContextWorkItemViewOutput, "work_item_id" | "goal" | "phase" | "wait" | "result_version">;

/** One state phrase from the recorded phase, wait and latest result version. */
export function planItemStatus(item: PlanItem, _items: readonly PlanItem[]): PageHeadStatus {
  const version = item.result_version == null ? "" : ` · v${item.result_version}`;
  if (item.phase === "completed") return { tone: "done", word: t("personal.planState.done") + version };
  if (item.phase === "cancelled") return { tone: "neutral", word: t("personal.planState.cancelled") };
  if (item.wait !== null) return { tone: "wait", word: t(`personal.planState.wait.${item.wait.wait.kind}`) };
  if (item.phase === "active") return { tone: "active", word: t("personal.planState.active") + version };
  return { tone: "neutral", word: t("personal.planState.ready") };
}
