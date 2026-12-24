import { t } from "@/infra/i18n/t";

export type ChannelProcessingState =
  | "idle"
  | "sending"
  | "working"
  | "decision"
  | "waiting";

/**
 * The chat's processing state from the one presented Agent status the header
 * states, so the footer cannot say something the header does not. Failed,
 * archived, closing and closed Agents are not processing; the failure has its own notice.
 */
export function processingStateOf(status: { state: "working" | "needs_you" | "waiting" | "failed" | "idle" | "paused" | "archived" | "closed" | "closing" } | null | undefined): ChannelProcessingState {
  switch (status?.state) {
    case "working": return "working";
    case "needs_you": return "decision";
    case "waiting": return "waiting";
    default: return "idle";
  }
}

/** What a person hears for the states the chat shows no capsule for: the status the header states. */
export function processingAnnouncement(state: ChannelProcessingState, label?: string | null): string | null {
  if (state === "waiting") return label ?? t("personal.agentStatus.waiting");
  return state === "working" ? label ?? t("personal.agentStatus.processing") : null;
}

/** The visible state label. Working and waiting have none; the workspace status line says those. */
export function processingIndicatorLabel(state: ChannelProcessingState): string | null {
  if (state === "decision") return t("personal.agentStatus.decision");
  return null;
}
