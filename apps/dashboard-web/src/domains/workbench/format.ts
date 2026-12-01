import type { LeafCardTone } from "@/primitives/LeafCard";
import type { StepMode } from "@/generated/ui/schemas";
import type { TranslationKey } from "@/infra/i18n";
import { t } from "@/infra/i18n/t";
import { formatSpan } from "@/primitives/span";
import {
  formatAbsoluteInstant,
  formatLifecycleParts,
  formatRelativeInstant,
  type LifecycleTimestampParts,
} from "@/primitives/timeFormat";

// The single authority for turning a recorded instant into display text is
// `primitives/timeFormat.ts` — it is shared with the events and chat
// domains, which have no reason to depend on a workbench module for a
// cross-domain concern. These three names are kept as re-exports (not
// reimplementations) because callers throughout `domains/workbench` still
// import them from here; there is exactly one implementation, reachable
// through two module paths.
export {
  formatAbsoluteInstant as formatTime,
  formatRelativeInstant as formatRelativeTime,
  formatLifecycleParts as formatLifecycleTimestamp,
  type LifecycleTimestampParts,
};

// Compact token count for the task health line: 999 stays, 1000+ becomes "1.2k".
export function formatTokenCount(tokens: number): string {
  if (tokens < 1000) {
    return String(tokens);
  }
  return `${(tokens / 1000).toFixed(1)}k`;
}

export function titleCase(value: string | null | undefined): string {
  return String(value || "unknown")
    .replaceAll("_", " ")
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

const STEP_MODE_LABEL_KEYS = {
  compression: "workbench.taskCanvas.stepModeCompression",
  maintenance: "workbench.taskCanvas.stepModeMaintenance",
} as const satisfies Record<Exclude<StepMode, "normal">, TranslationKey>;

export function stepModeLabel(mode: StepMode): string {
  if (mode === "normal") {
    return "";
  }
  return t(STEP_MODE_LABEL_KEYS[mode]);
}

// `step_result_status` (`step_projection.py`) emits `DashboardStepResultStatus`:
// "active" for a Step whose terminal has not committed yet, the terminal kind,
// "partial" for a failed terminal whose return was not taken, or "interrupted"
// for a Step stopped before any of its code began. A value
// outside that closed set — an older recording this build does not
// name — falls back to its own title-cased word rather than hiding a fact.
const STEP_STATUS_LABEL_KEYS: Readonly<Record<string, TranslationKey>> = {
  active: "workbench.stepDetailInspector.stepStatusActive",
  completed: "workbench.stepDetailInspector.stepStatusCompleted",
  failed: "workbench.stepDetailInspector.stepStatusFailed",
  error: "workbench.stepDetailInspector.stepStatusError",
  cancelled: "workbench.stepDetailInspector.stepStatusCancelled",
  partial: "workbench.stepDetailInspector.stepStatusPartial",
  interrupted: "workbench.stepDetailInspector.stepStatusInterrupted",
};

/** The recorded Step status, read wherever it is shown other than as a tone. */
export function stepStatusLabel(status: string): string {
  const key = STEP_STATUS_LABEL_KEYS[status.trim().toLowerCase()];
  return key === undefined ? titleCase(status) : t(key);
}

// `OperationOutcome` (`perdura.abi.execution.syscall`): the closed set of ways one
// operation can end. Read by every surface that names a Tool call's or a late
// async result's own ending — a Step's Tool call row, its unattributed async
// results, and a Work Item's attributed executions all read this one
// authority rather than each formatting the recorded word its own way.
const OPERATION_OUTCOME_LABEL_KEYS: Readonly<Record<string, TranslationKey>> = {
  succeeded: "workbench.stepDetailInspector.operationOutcomeSucceeded",
  failed: "workbench.stepDetailInspector.operationOutcomeFailed",
  timed_out: "workbench.stepDetailInspector.operationOutcomeTimedOut",
  cancelled: "workbench.stepDetailInspector.operationOutcomeCancelled",
  outcome_unknown: "workbench.stepDetailInspector.operationOutcomeUnknown",
};

/** The recorded `OperationOutcome` a call or async result settled with. */
export function operationOutcomeLabel(outcome: string): string {
  const key = OPERATION_OUTCOME_LABEL_KEYS[outcome.trim().toLowerCase()];
  return key === undefined ? titleCase(outcome) : t(key);
}

export function statusTone(status: string | null | undefined): LeafCardTone {
  const text = String(status || "").toLowerCase();
  if (text.includes("failed") || text.includes("error")) {
    return "danger";
  }
  if (
    text.includes("suspended") ||
    text.includes("waiting") ||
    text.includes("pending") ||
    text.includes("queued") ||
    text.includes("preempted")
  ) {
    return "wait";
  }
  if (
    text.includes("done") ||
    text.includes("accepted") ||
    text.includes("complete")
  ) {
    return "done";
  }
  if (text.includes("doing") || text.includes("active") || text.includes("running")) {
    return "active";
  }
  return "neutral";
}

// Maps every step status the backend can emit to exactly one dot tone. The keys are
// the StepOutputStatus enum (normal/finish/suspended/error/crash) plus the
// interrupted/unknown_exit literals from step_exec, plus "active" for a step whose
// terminal is not yet committed (see _step_view). This is a distinct authority from
// statusTone above, which classifies free-form task/bucket lifecycle words by
// substring — statusTone maps "normal"/"finish"/"crash" to neutral, whereas a step
// outcome treats them as done/done/danger, so the two must not be merged.
const STEP_DOT_TONE_BY_STATUS: Record<string, LeafCardTone> = {
  active: "active",
  completed: "done",
  failed: "danger",
  normal: "done",
  finish: "done",
  suspended: "wait",
  error: "danger",
  crash: "danger",
  partial: "neutral",
  interrupted: "neutral",
  unknown_exit: "neutral",
};

export function stepDotTone(status: string): LeafCardTone {
  return STEP_DOT_TONE_BY_STATUS[status.toLowerCase()] ?? "neutral";
}

export function isFailedStepStatus(status: string): boolean {
  return stepDotTone(status) === "danger";
}

/**
 * Total measured duration of a step, or null when the runtime measured none of
 * it. Absent parts are skipped rather than counted as zero: a step recorded
 * before execution timing existed has no duration, which is not the same as
 * having taken no time.
 */
export function measuredStepDurationMs(step: {
  inference_ms?: number | null;
  exec_ms?: number | null;
}): number | null {
  const measured = [step.inference_ms, step.exec_ms].filter(
    (value): value is number => typeof value === "number",
  );
  if (measured.length === 0) {
    return null;
  }
  return measured.reduce((total, value) => total + value, 0);
}

/**
 * A measured duration in the shared span format, or an explicit dash when
 * nothing was measured: an unmeasured duration is not a short one.
 */
export function formatMeasuredWallTime(milliseconds: number | null): string {
  if (milliseconds === null) {
    return "—";
  }
  return formatSpan(milliseconds / 1000);
}
