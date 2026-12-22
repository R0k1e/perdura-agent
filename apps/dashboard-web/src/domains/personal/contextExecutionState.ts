import type { DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";

export function receiverExecution(runs: readonly DashboardInferenceSummaryViewOutput[], selectedRunId: string | null) {
  if (selectedRunId !== null) return runs.find((run) => run.inference_id === selectedRunId) ?? null;
  // The Context progress projection orders execution evidence newest first.
  return runs[0] ?? null;
}
