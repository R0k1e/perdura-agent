import { z } from "zod";
import { ApiError } from "./apiError";

/** The facts a Context detail read states about whether its Agent is open. */
type AgentOpenness = Readonly<{ layer?: string | null; lifecycle?: string | null; reopens_on_message?: boolean }>;

/**
 * Whether the Host takes a person's message, name or instructions for this
 * Agent. It reopens a child Agent that Perdura closed, and waits for one that is
 * still closing. A workspace closes only when a person archives it.
 */
export function takesMessages(agent: AgentOpenness | undefined): boolean {
  return agent?.lifecycle === "open" || agent?.reopens_on_message === true || (agent?.lifecycle === "closing" && agent.layer === "child");
}

const closedAgentDetail = z.object({
  reason: z.enum(["context_not_open", "ancestor_not_open"]),
  context_id: z.string().min(1),
  lifecycle: z.enum(["closing", "closed"]),
});
export type ClosedAgentRefusal = z.infer<typeof closedAgentDetail>;

/** The refusal of a request whose Agent, or one above it, is closed or closing. */
export function closedAgentRefusal(failure: unknown): ClosedAgentRefusal | null {
  if (!(failure instanceof ApiError) || failure.failure.kind !== "problem") return null;
  const detail = closedAgentDetail.safeParse(failure.failure.problem.detail);
  return detail.success ? detail.data : null;
}
