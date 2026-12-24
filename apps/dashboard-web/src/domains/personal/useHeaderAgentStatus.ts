import { useRef } from "react";
import { useMutationState } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import type { DashboardContextDetailViewOutput, DashboardContextProgressViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { presentedAgentStatus, type PresentedAgentStatus } from "./AgentStatusLine";

/** The key every message send to a conversation's Agent runs under, so the header can follow it. */
export const conversationSendKey = (connectionId: string, contextId: string) => ["conversation-send", connectionId, contextId] as const;

const runsSignature = (progress: DashboardContextProgressViewOutput | undefined) => progress === undefined ? null : progress.inferences.map(run => `${run.inference_id}:${run.phase}`).join(",");

/**
 * The header's status for one conversation. A message the person just sent
 * reads as working from the moment it leaves the composer until the progress
 * shows what that message started: a change to its Runs, or a state other than
 * the one it stated at the send. A failed send shows the progress as it is.
 */
export function useHeaderAgentStatus(target: ContextTarget | null, progress: DashboardContextProgressViewOutput | undefined, agent?: DashboardContextDetailViewOutput): PresentedAgentStatus | null {
  const recorded = presentedAgentStatus(progress, agent);
  const sends = useMutationState({
    filters: { mutationKey: conversationSendKey(target?.connectionId ?? "none", target?.contextId ?? "none") },
    select: (mutation) => ({ status: mutation.state.status, submittedAt: mutation.state.submittedAt }),
  });
  const latest = sends.reduce<(typeof sends)[number] | null>((newest, send) => newest === null || send.submittedAt >= newest.submittedAt ? send : newest, null);
  // The Runs as they stood when the latest send started, and whether the progress has since answered it.
  const baseline = useRef<{ submittedAt: number; runs: string | null; state: string | undefined; answered: boolean } | null>(null);
  if (latest === null || latest.status === "idle") return recorded;
  if (baseline.current?.submittedAt !== latest.submittedAt) baseline.current = { submittedAt: latest.submittedAt, runs: runsSignature(progress), state: recorded?.state, answered: false };
  const current = baseline.current;
  if (!current.answered && latest.status === "success") {
    const newState = recorded !== null && recorded.state !== "idle" && recorded.state !== current.state;
    if (newState || runsSignature(progress) !== current.runs) current.answered = true;
  }
  if (latest.status === "error" || current.answered) return recorded;
  return { state: "working", startedAt: null, observedAt: progress?.observed_at ?? 0, label: t("personal.agentLine.working") };
}
