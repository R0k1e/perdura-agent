import type { LeafCardTone } from "@/primitives/LeafCard";
import type { DashboardCodeRunStatus, DashboardCodeRunViewOutput, OperationOutcome } from "@/generated/ui/schemas";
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

/** A CodeRun's state in words, wherever it is shown other than as a tone. */
export function codeRunStatusLabel(status: DashboardCodeRunStatus): string {
  return t(`workbench.codeRun.status.${status}`);
}

/** The recorded outcome an Operation settled with. */
export function operationOutcomeLabel(outcome: OperationOutcome): string {
  return t(`workbench.codeRun.operationOutcome.${outcome}`);
}

const CODE_RUN_TONE: Readonly<Record<DashboardCodeRunStatus, LeafCardTone>> = {
  queued: "neutral",
  running: "active",
  succeeded: "done",
  failed: "danger",
  cancelled: "neutral",
  interrupted: "neutral",
  needs_decision: "wait",
};

export function codeRunTone(status: DashboardCodeRunStatus): LeafCardTone {
  return CODE_RUN_TONE[status];
}

export function isFailedCodeRun(status: DashboardCodeRunStatus): boolean {
  return status === "failed";
}

/**
 * What the model call and the code together took, or null when neither was
 * measured: an unmeasured duration is not a short one.
 */
export function codeRunDurationMs(codeRun: Pick<DashboardCodeRunViewOutput, "inference_ms" | "execution_ms">): number | null {
  const measured = [codeRun.inference_ms, codeRun.execution_ms].filter((value) => value != null);
  return measured.length === 0 ? null : measured.reduce((total, value) => total + value, 0);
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
