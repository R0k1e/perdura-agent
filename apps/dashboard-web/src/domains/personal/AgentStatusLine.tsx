import { Inline } from "@/primitives/StyleUtilities";
import type { DashboardCodeExecutionViewOutput, DashboardContextDirectoryItemViewOutput, DashboardContextProgressViewOutput, DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";
import { StatusDot, type StatusTone } from "@/primitives/StatusDot";
import { t } from "@/infra/i18n/t";
import { useRunningDuration } from "@/primitives/RunningDuration";
import { formatSpan } from "@/primitives/span";
import { agentStatus } from "./agentStatus";
import { isLiveRun, recordedWait, runsNewestFirst } from "./pageStatus";
import { failureCause } from "./runFailure";
import { whenTruncated } from "@/primitives/tooltip";

/** What a Context detail or directory row states about an Agent's lifecycle. */
type AgentLifecycle = Readonly<{ lifecycle: string | null; reopens_on_message?: boolean }>;

type WaitingStatus = Readonly<{ state: "waiting"; label: string; timer?: true }>;

export type PresentedAgentStatus =
  | Readonly<{ state: "working"; startedAt: number | null; observedAt: number; label: string }>
  | WaitingStatus
  | Readonly<{ state: "needs_you" | "failed" | "idle" | "paused" | "archived" | "closed" | "closing"; label: string }>;

function waitStatus(progress: DashboardContextProgressViewOutput): WaitingStatus {
  const { timerPhrase, subject } = recordedWait(progress);
  if (timerPhrase !== null) return { state: "waiting", label: timerPhrase, timer: true };
  return { state: "waiting", label: subject === null ? t("personal.agentLine.waiting") : t("personal.waitingFor", { subject }) };
}

/** What every surface needs to state an Agent: the recorded runs, what is pending and what a wait waits for. */
type AgentStatusFacts = Readonly<{
  agent: AgentLifecycle | null | undefined;
  pendingDecisions: number;
  runs: readonly DashboardInferenceSummaryViewOutput[];
  needsAttention: boolean;
  observedAt: number;
  waitsOnlyForReply: boolean;
  waitStatus: () => WaitingStatus;
  /** The person paused it; nothing runs until they resume it. */
  paused: boolean;
  /** The failed attempts of the model request the live CodeRun waits to retry. */
  providerAttempts: number | null;
  codeExecution: DashboardCodeExecutionViewOutput | null;
}>;

/**
 * The one statement of what an Agent is doing, for every surface that states it.
 * An archived workspace is archived whatever its last Run recorded, and an Agent
 * Perdura closed says that a message reopens it. Null only
 * before the progress is read; once it is, the Agent always has a stated state.
 */
export function presentedAgentStatus(progress: DashboardContextProgressViewOutput | undefined, agent?: AgentLifecycle | null): PresentedAgentStatus | null {
  if (progress === undefined) return null;
  return presentFacts({ agent, pendingDecisions: progress.pending_requests.length, runs: runsNewestFirst(progress.inferences), needsAttention: progress.attention_inference_id != null, observedAt: progress.observed_at, waitsOnlyForReply: progress.waits_only_for_reply, waitStatus: () => waitStatus(progress), paused: progress.paused === true, providerAttempts: progress.provider_retry?.attempts ?? null, codeExecution: progress.code_execution ?? null });
}

/** The same statement for a listed workspace: its directory item carries the one wait fact the statement reads. */
export function presentedDirectoryStatus(item: DashboardContextDirectoryItemViewOutput): PresentedAgentStatus {
  return presentFacts({ agent: item, pendingDecisions: item.pending_request_count ?? 0, runs: item.latest_inference == null ? [] : [item.latest_inference], needsAttention: (item.failed_inference_count ?? 0) > 0, observedAt: 0, waitsOnlyForReply: item.waits_only_for_reply, waitStatus: () => ({ state: "waiting", label: t("personal.agentLine.waiting") }), paused: item.paused === true, providerAttempts: item.provider_retry?.attempts ?? null, codeExecution: item.code_execution ?? null });
}

/** The tone of the dot beside a presented status, wherever a Work is listed. */
export function presentedStatusTone(state: PresentedAgentStatus["state"]): StatusTone {
  return { working: "active", needs_you: "attention", failed: "danger", waiting: "wait", idle: "neutral", paused: "wait", archived: "neutral", closed: "neutral", closing: "neutral" }[state] as StatusTone;
}

function codeActivity(code: DashboardCodeExecutionViewOutput): string {
  if (!code.active) return t("personal.agentLine.codeQueued");
  if (code.waits.length === 0) return t("personal.agentLine.codeRunning");
  const labels = code.waits.map(wait => ({
    reply: t("personal.agentLine.codeWaitReply"),
    work_item: t("personal.agentLine.codeWaitWorkItem"),
    download: t("personal.agentLine.codeWaitDownload"),
    operation: t("personal.agentLine.codeWaitOperation"),
  })[wait]);
  return labels.join(" · ");
}

/** The status of a closed Agent: one a message reopens, or one a person archived. */
export function closedAgentStatus(agent: AgentLifecycle): PresentedAgentStatus {
  return agent.reopens_on_message === true ? { state: "closed", label: t("personal.closedStatus") } : { state: "archived", label: t("personal.archivedStatus") };
}

function presentFacts({ agent, pendingDecisions, runs, needsAttention, observedAt, waitsOnlyForReply, waitStatus: describeWait, paused, providerAttempts, codeExecution }: AgentStatusFacts): PresentedAgentStatus {
  if (agent?.lifecycle === "closed") return closedAgentStatus(agent);
  if (agent?.lifecycle === "closing") return { state: "closing", label: t("personal.lifecycle.closing") };
  const status = agentStatus({ available: true, pendingDecisions, runs, needsAttention });
  // A paused Agent does nothing until it is resumed, whatever its last Run recorded; only a question for the person comes first.
  if (paused && status !== "decision") return { state: "paused", label: t("personal.agentLine.paused") };
  if (codeExecution !== null && status !== "decision") {
    const activity = codeActivity(codeExecution);
    if (status === "processing") {
      const foreground = providerAttempts === null ? t("personal.agentLine.working")
        : t("personal.agentLine.providerRetry", { count: providerAttempts });
      return { state: "working", startedAt: null, observedAt, label: `${foreground} · ${activity}` };
    }
    if (codeExecution.active && codeExecution.waits.length > 0) return { state: "waiting", label: activity };
    return { state: "working", startedAt: null, observedAt, label: activity };
  }
  switch (status) {
    case "processing": {
      if (providerAttempts !== null) return { state: "waiting", label: t("personal.agentLine.providerRetry", { count: providerAttempts }) };
      const live = runs.find(isLiveRun);
      return { state: "working", startedAt: live?.phase === "running" ? live.started_at ?? null : null, observedAt, label: t("personal.agentLine.working") };
    }
    case "decision": return { state: "needs_you", label: t("personal.agentLine.needsYou") };
    case "problem": {
      const label = runs[0] === undefined ? t("personal.agentLine.failed") : t("personal.agentLine.failedBecause", { cause: failureCause(runs[0]) });
      return { state: "failed", label };
    }
    case "waiting": {
      if (waitsOnlyForReply) return { state: "idle", label: t("personal.agentLine.idle") };
      return describeWait();
    }
    default: return { state: "idle", label: t("personal.agentLine.idle") };
  }
}

function Elapsed({ startedAt, observedAt, receivedAt }: { startedAt: number; observedAt: number; receivedAt: number }) {
  const elapsed = useRunningDuration(startedAt, observedAt, receivedAt);
  return <span className="agent-status-elapsed" aria-hidden="true">· {formatSpan(elapsed / 1000)}</span>;
}

/**
 * Beside the conversation's name, with the dot the page header and sidebar draw
 * for the same state. A closed Agent's label is shorter here, where the full one
 * would be cut before it says what reopens it. The seconds stay out of the announcement, which speaks once per state.
 */
export function AgentStatusLine({ status, receivedAt }: { status: PresentedAgentStatus | null; receivedAt: number }) {
  return <Inline as="span" align="center" gap="tight" className="perdura-text-metadata perdura-text-regular agent-status-line" role="status" data-state={status?.state} data-timer={status?.state === "waiting" ? status.timer : undefined}>{status === null ? null : <><StatusDot tone={presentedStatusTone(status.state)} /><span className="agent-status-label" {...whenTruncated()}>{status.state === "closed" ? t("personal.closedShortStatus") : status.label}</span>{status.state === "working" && status.startedAt !== null ? <Elapsed startedAt={status.startedAt} observedAt={status.observedAt} receivedAt={receivedAt} /> : null}</>}</Inline>;
}
