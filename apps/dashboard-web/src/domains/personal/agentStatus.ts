import type { DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";

export type AgentStatus = "unavailable" | "decision" | "processing" | "waiting" | "problem" | "idle";

/**
 * `needsAttention` is the backend's attention rule: a finally failed Run the person is shown.
 * Only the newest Run waits: an older one parked before newer work stays recorded as waiting.
 */
export function agentStatus({ available, pendingDecisions, runs, needsAttention }: {
  available: boolean;
  pendingDecisions: number;
  runs: readonly DashboardInferenceSummaryViewOutput[];
  needsAttention: boolean;
}): AgentStatus {
  if (!available) return "unavailable";
  if (pendingDecisions > 0) return "decision";
  if (runs.some((run) => ["queued", "running", "pausing", "cancelling"].includes(run.phase))) return "processing";
  const newest = runs.reduce<DashboardInferenceSummaryViewOutput | undefined>((latest, run) => latest === undefined || run.admitted_at > latest.admitted_at ? run : latest, undefined);
  if (newest !== undefined && (newest.phase === "waiting" || newest.phase === "paused")) return "waiting";
  if (needsAttention) return "problem";
  return "idle";
}
