import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import type {
  DashboardChannelActivityItemOutput,
  DashboardCodeRunOrigin,
  DashboardCodeRunRefOutput,
  DashboardCodeRunStatus,
  DashboardCodeRunWakeKind,
  OperationOutcomeOutput,
} from "@/generated/ui/schemas";
import type { ContextFocus } from "@/app/contextTarget";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";

// Two positions on one axis, not two modes. View-only: never carried in the URL,
// never persisted across sessions: every visit opens in conversation-only.
export type FlowDensity = "conversation_only" | "full_activity";

export const FLOW_DENSITY_CONVERSATION_ONLY: FlowDensity = "conversation_only";
export const FLOW_DENSITY_FULL_ACTIVITY: FlowDensity = "full_activity";

export type FlowRowKind =
  | "message"
  | "interaction"
  | "interaction_reply"
  | "spawn"
  | "event_firing"
  | "code_run";

// A message-shaped row is not re-typed here: whether one Message reads as
// `message`, `interaction` or `interaction_reply` is exactly the branch
// `ChannelThread.renderThreadRow` already computes from `interactionRequest` /
// `interactionResponse`, so this stays a projection of that same decision
// rather than a second place that decides it.
export function messageFlowRowKind(
  event: ChannelChatEventViewModel,
): "message" | "interaction" | "interaction_reply" {
  if (event.interactionRequest !== null) {
    return "interaction";
  }
  if (event.interactionResponse !== null) {
    return "interaction_reply";
  }
  return "message";
}

// Builds the correctly-discriminated row for one Message. The one place that
// wraps a `ChannelChatEventViewModel` into the flow's row shape — whoever
// merges the two streams calls this per Message rather than constructing the
// literal object inline, so the classification stays this single function's
// knowledge.
export function toChannelFlowMessageShapedRow(
  event: ChannelChatEventViewModel,
  orderKey?: number,
): ChannelFlowMessageShapedRow {
  const kind = messageFlowRowKind(event);
  if (kind === "interaction") {
    return orderKey === undefined ? { kind: "interaction", event } : { kind: "interaction", event, orderKey };
  }
  if (kind === "interaction_reply") {
    return orderKey === undefined ? { kind: "interaction_reply", event } : { kind: "interaction_reply", event, orderKey };
  }
  return orderKey === undefined ? { kind: "message", event } : { kind: "message", event, orderKey };
}

export type ChannelFlowMessageRow = {
  kind: "message";
  event: ChannelChatEventViewModel;
  orderKey?: number;
};

export type ChannelFlowInteractionRow = {
  kind: "interaction";
  event: ChannelChatEventViewModel;
  orderKey?: number;
};

export type ChannelFlowInteractionReplyRow = {
  kind: "interaction_reply";
  event: ChannelChatEventViewModel;
  orderKey?: number;
};

export type ChannelFlowMessageShapedRow =
  | ChannelFlowMessageRow
  | ChannelFlowInteractionRow
  | ChannelFlowInteractionReplyRow;

export type ChannelFlowSpawnRow = {
  kind: "spawn";
  id: string;
  sentAt: number;
  sentAtLabel: string;
  orderKey?: number;
  spawnedContextId: string;
  spawnedContextLabel: string;
  originatingCodeRun: DashboardCodeRunRefOutput | null;
};

export type ChannelFlowEventFiringDetailRow = {
  kind: "event_firing";
  folded: false;
  id: string;
  activityId: string;
  sentAt: number;
  sentAtLabel: string;
  orderKey?: number;
  subscriptionId: string;
  subscriptionLabel: string;
  sourceLabel?: string;
  actionLabel?: string;
  outcome: OperationOutcomeOutput | null;
  cadence: boolean;
};

export type ChannelFlowFoldedEventFiringsRow = {
  kind: "event_firing";
  folded: true;
  id: string;
  sentAt: number;
  sentAtLabel: string;
  orderKey?: number;
  subscriptionId: string;
  subscriptionLabel: string;
  foldedFiringCount: number;
  spanStartAt: number;
  spanStartAtLabel: string;
};

export type ChannelFlowEventFiringRow =
  | ChannelFlowEventFiringDetailRow
  | ChannelFlowFoldedEventFiringsRow;

// The four classes a CodeRun's own change can fall into: namespace additions or
// changes (variables, functions, handles) plus external operations.
export type CodeRunChangeClass = "variables" | "functions" | "handles" | "operations";

export type ChannelFlowCodeRunChange = {
  changeClass: CodeRunChangeClass;
  count: number;
};

// One recorded CodeRun, not yet folded into a silent run.
export type ChannelFlowCodeRunDetailRow = {
  kind: "code_run";
  folded: false;
  id: string;
  codeRun: DashboardCodeRunRefOutput;
  number: number;
  sentAt: number;
  sentAtLabel: string;
  orderKey?: number;
  // Recorded title, or null when absent — never substituted with headCallLabel.
  title: string | null;
  headCallLabel: string | null;
  executionMs: number | null;
  // Server-computed total measured execution duration for a complete contiguous
  // execution group containing this row; never computed in the browser.
  groupDurationMs?: number | null;
  status: DashboardCodeRunStatus;
  origin: DashboardCodeRunOrigin;
  wakeKind?: DashboardCodeRunWakeKind | null;
  changes: readonly ChannelFlowCodeRunChange[];
  // False when the CodeRun carries no recorded namespace change counts —
  // distinct from recorded all-zero counts so unknown changes never fold.
  namespaceChangesRecorded: boolean;
};

// Replaces a run of two or more consecutive silent `ChannelFlowCodeRunDetailRow`s
// with one row stating their count.
export type ChannelFlowFoldedCodeRunsRow = {
  kind: "code_run";
  folded: true;
  id: string;
  contextId: string;
  inferenceId: string | null;
  sentAt: number;
  sentAtLabel: string;
  orderKey?: number;
  groupDurationMs?: number | null;
  foldedCodeRunCount: number;
};

export type ChannelFlowCodeRunRow =
  | ChannelFlowCodeRunDetailRow
  | ChannelFlowFoldedCodeRunsRow;

export type ChannelFlowRow =
  | ChannelFlowMessageShapedRow
  | ChannelFlowSpawnRow
  | ChannelFlowEventFiringRow
  | ChannelFlowCodeRunRow;

export function flowRowSentAt(row: ChannelFlowRow): number {
  if (row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply") {
    return row.event.sentAt;
  }
  return row.sentAt;
}

export function flowRowOrderKey(row: ChannelFlowRow): number | undefined {
  return row.orderKey;
}

export function flowRowId(row: ChannelFlowRow): string {
  if (row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply") {
    return row.event.id;
  }
  return row.id;
}

export type FlowRowDestination =
  | { kind: "focus"; focus: ContextFocus; codeRun?: DashboardCodeRunRefOutput }
  | { kind: "context"; contextId: string };

export function flowRowDestination(row: ChannelFlowRow): FlowRowDestination | null {
  if (row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply") {
    return null;
  }
  if (row.kind === "spawn") {
    return { kind: "context", contextId: row.spawnedContextId };
  }
  if (row.kind === "event_firing") {
    return row.folded
      ? null
      : { kind: "focus", focus: { kind: "event", eventId: row.subscriptionId, activityId: row.activityId } };
  }
  return row.folded
    ? null
    : {
        kind: "focus",
        focus: { kind: "code_run", codeRunId: row.codeRun.code_run_id },
        codeRun: row.codeRun,
      };
}

// A CodeRun recorded as genuinely changing nothing visible: namespace counts
// were recorded and all zero, no operations ran, and it did not fail, interrupt
// or remain in progress.
export function isSilentCodeRunDetailRow(row: ChannelFlowCodeRunDetailRow): boolean {
  return (
    row.namespaceChangesRecorded &&
    row.changes.length === 0 &&
    row.status !== "failed" &&
    row.status !== "interrupted" &&
    row.status !== "queued" &&
    row.status !== "running"
  );
}

// Collapses every run of two or more consecutive silent CodeRuns into one
// folded row stating their count. A lone silent CodeRun, a CodeRun with any
// change, a failed/running CodeRun, or one whose namespace counts were not
// recorded stays rendered on its own.
export function foldSilentFlowCodeRuns(
  rows: readonly ChannelFlowRow[],
): ChannelFlowRow[] {
  const result: ChannelFlowRow[] = [];
  let silentRun: ChannelFlowCodeRunDetailRow[] = [];
  const flush = () => {
    if (silentRun.length === 1) {
      result.push(silentRun[0]!);
    } else if (silentRun.length > 1) {
      const first = silentRun[0]!;
      result.push({
        kind: "code_run",
        folded: true,
        id: `folded:${first.id}`,
        contextId: first.codeRun.context_id,
        inferenceId: first.codeRun.inference_id,
        sentAt: first.sentAt,
        sentAtLabel: first.sentAtLabel,
        orderKey: first.orderKey,
        groupDurationMs: first.groupDurationMs,
        foldedCodeRunCount: silentRun.length,
      });
    }
    silentRun = [];
  };
  for (const row of rows) {
    if (row.kind === "code_run" && !row.folded && isSilentCodeRunDetailRow(row)) {
      silentRun.push(row);
      continue;
    }
    flush();
    result.push(row);
  }
  flush();
  return result;
}

export function foldCadenceFlowEventFirings(
  rows: readonly ChannelFlowRow[],
): ChannelFlowRow[] {
  const bySubscription = new Map<string, ChannelFlowEventFiringDetailRow[]>();
  const passthrough: ChannelFlowRow[] = [];
  for (const row of rows) {
    if (row.kind !== "event_firing" || row.folded || !row.cadence) {
      passthrough.push(row);
      continue;
    }
    const group = bySubscription.get(row.subscriptionId);
    if (group === undefined) {
      bySubscription.set(row.subscriptionId, [row]);
    } else {
      group.push(row);
    }
  }
  const resolved: ChannelFlowRow[] = [...passthrough];
  for (const group of bySubscription.values()) {
    if (group.length === 1) {
      resolved.push(group[0]!);
      continue;
    }
    const sorted = [...group].sort((left, right) => left.sentAt - right.sentAt);
    const first = sorted[0]!;
    const last = sorted[sorted.length - 1]!;
    resolved.push({
      kind: "event_firing",
      folded: true,
      id: `folded_event_firing:${last.subscriptionId}:${last.id}`,
      sentAt: last.sentAt,
      sentAtLabel: last.sentAtLabel,
      orderKey: last.orderKey,
      subscriptionId: last.subscriptionId,
      subscriptionLabel: last.subscriptionLabel,
      foldedFiringCount: sorted.length,
      spanStartAt: first.sentAt,
      spanStartAtLabel: first.sentAtLabel,
    });
  }
  return resolved.sort((left, right) => {
    const timeDiff = flowRowSentAt(left) - flowRowSentAt(right);
    if (timeDiff !== 0) return timeDiff;
    const leftOrder = flowRowOrderKey(left);
    const rightOrder = flowRowOrderKey(right);
    if (leftOrder !== undefined && rightOrder !== undefined) return leftOrder - rightOrder;
    return 0;
  });
}

// Projects one server channel-activity CodeRun item into a flow row without
// performing any arithmetic on server facts.
export function codeRunActivityToFlowRow(
  item: DashboardChannelActivityItemOutput,
): ChannelFlowCodeRunDetailRow | null {
  if (item.kind !== "code_run" || item.code_run == null) {
    return null;
  }
  const codeRun = item.code_run;
  const counts = codeRun.namespace_change_counts ?? null;
  const changes: ChannelFlowCodeRunChange[] = [];
  if (counts !== null) {
    if (counts.variables > 0) changes.push({ changeClass: "variables", count: counts.variables });
    if (counts.functions > 0) changes.push({ changeClass: "functions", count: counts.functions });
    if (counts.handles > 0) changes.push({ changeClass: "handles", count: counts.handles });
  }
  if (codeRun.operations.length > 0) {
    changes.push({ changeClass: "operations", count: codeRun.operations.length });
  }
  return {
    kind: "code_run",
    folded: false,
    id: `code_run:${codeRun.code_run_id}`,
    codeRun: {
      context_id: codeRun.context_id,
      inference_id: codeRun.inference_id,
      code_run_id: codeRun.code_run_id,
    },
    number: codeRun.number,
    sentAt: item.recorded_at * 1000,
    sentAtLabel: formatAbsoluteInstant(item.recorded_at),
    orderKey: item.order_key,
    title: codeRun.title,
    headCallLabel: codeRun.head_call ?? null,
    executionMs: codeRun.execution_ms ?? null,
    groupDurationMs: item.group_duration_ms ?? null,
    status: codeRun.status,
    origin: codeRun.origin,
    wakeKind: codeRun.wake_kind ?? null,
    changes,
    namespaceChangesRecorded: counts !== null,
  };
}

// The one place density decides what is visible.
//
// `conversation_only` keeps only the exchange (messages, interactions, spawns).
// `full_activity` interleaves executions (excluding maintenance) and event
// firings, folding runs of silent CodeRuns and repeated cadence firings.
export function filterFlowRowsByDensity(
  rows: readonly ChannelFlowRow[],
  density: FlowDensity,
): ChannelFlowRow[] {
  if (density === "full_activity") {
    const visibleRows = rows.filter(
      (row) =>
        row.kind !== "code_run" ||
        row.folded ||
        (row.origin !== "maintenance" && row.wakeKind !== "maintenance"),
    );
    return foldCadenceFlowEventFirings(foldSilentFlowCodeRuns(visibleRows));
  }
  return rows.filter((row) => row.kind !== "code_run" && row.kind !== "event_firing");
}
