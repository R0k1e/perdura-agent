import type { StatusTone } from "@/primitives/StatusDot";
import type { DashboardCodeRunStatus, DashboardCodeRunViewOutput, OperationOutcome } from "@/generated/ui/schemas";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { formatSpan } from "@/primitives/span";

const REQUEST_SECTIONS = new Map<string, TranslationKey>([
  ["system", "workbench.inferenceRequest.sections.system"],
  ["standing", "workbench.inferenceRequest.sections.standing"],
  ["history", "workbench.inferenceRequest.sections.history"],
  ["tail", "workbench.inferenceRequest.sections.tail"],
  ["current", "workbench.inferenceRequest.sections.current"],
  ["replay", "workbench.inferenceRequest.sections.replay"],
]);

/** A section added by another version keeps its recorded name. */
export function requestSectionLabel(name: string): string {
  const key = REQUEST_SECTIONS.get(name);
  return key === undefined ? name : t(key);
}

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

const CODE_RUN_TONE: Readonly<Record<DashboardCodeRunStatus, StatusTone>> = {
  queued: "neutral",
  running: "active",
  succeeded: "done",
  failed: "danger",
  cancelled: "neutral",
  interrupted: "neutral",
  needs_decision: "wait",
  unreadable: "neutral",
};

export function codeRunTone(status: DashboardCodeRunStatus): StatusTone {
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
