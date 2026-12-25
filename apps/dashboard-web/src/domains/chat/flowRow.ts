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

// Three separate types, not one type with a three-way `kind` union: TypeScript's
// control-flow narrowing eliminates a whole union member on a discriminant
// equality check only when that member's own discriminant is a single literal.
// A shared three-way literal here would narrow correctly on the matching branch
// but never narrow *away* on the non-matching one, which is exactly the branch
// `filterFlowRowsByDensity` and every row dispatcher relies on.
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

// A Context spawning another Context. `originatingCodeRun` is the CodeRun that
// issued the spawn, when one is known.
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

// A single recorded event firing, not yet folded into a recurring
// subscription's run.
export type ChannelFlowEventFiringDetailRow = {
  kind: "event_firing";
  folded: false;
  id: string;
  // This one fire's own identity, and the id its detail focus is addressed by.
  // Its own field rather than a substring of `id`: the row id is a rendering
  // key this domain composes, and re-parsing an identity back out of a composed
  // key is how the two come apart.
  activityId: string;
  sentAt: number;
  sentAtLabel: string;
  orderKey?: number;
  subscriptionId: string;
  subscriptionLabel: string;
  sourceLabel?: string;
  actionLabel?: string;
  outcome: OperationOutcomeOutput | null;
  // Whether this firing is one occurrence of a fixed-interval subscription.
  cadence: boolean;
};

// `foldCadenceFlowEventFirings` replaces every group of two or more
// `ChannelFlowEventFiringDetailRow`s sharing one `cadence` subscription with
// exactly one of these, carrying the group's real count and span. `kind` stays
// "event_firing": folding is a rendering state of the row, not a separate row
// kind.
export type ChannelFlowFoldedEventFiringsRow = {
  kind: "event_firing";
  folded: true;
  id: string;
  // The group's most recent fire — where the folded row sits in the flow's
  // recorded-time order.
  sentAt: number;
  sentAtLabel: string;
  orderKey?: number;
  subscriptionId: string;
  subscriptionLabel: string;
  foldedFiringCount: number;
  // The group's earliest fire, so the folded row can state the span it stands
  // in for ("N times, <start> – <end>") rather than only its own instant.
  spanStartAt: number;
  spanStartAtLabel: string;
};

export type ChannelFlowEventFiringRow =
  | ChannelFlowEventFiringDetailRow
  | ChannelFlowFoldedEventFiringsRow;

// The five classes a CodeRun's own change can fall into: namespace additions or
// changes (variables, functions, handles), internal/read-only operation calls
// (`calls`), and mutating calls whose effect reaches outside the Context
// (`operations`, marked distinctly with warning styling).
export type CodeRunChangeClass =
  | "variables"
  | "functions"
  | "handles"
  | "calls"
  | "operations";

export type ChannelFlowCodeRunChange = {
  changeClass: CodeRunChangeClass;
  // How many of that class this CodeRun touched — the row states a count,
  // never a recomputed list.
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
  // Recorded title, or null when absent — rendered as an explicit absence,
  // never substituted with headCallLabel.
  title: string | null;
  // The `canonical_code` head call, already reduced to one display line by the
  // server — this component parses no code.
  headCallLabel: string | null;
  // First non-empty line of the recorded failure or interruption cause, if any.
  errorSummary?: string | null;
  executionMs: number | null;
  // Server-computed total measured execution duration for a complete contiguous
  // execution group containing this row; never computed in the browser.
  groupDurationMs?: number | null;
  status: DashboardCodeRunStatus;
  origin: DashboardCodeRunOrigin;
  wakeKind: DashboardCodeRunWakeKind;
  changes: readonly ChannelFlowCodeRunChange[];
  // Whether the runtime recorded per-class namespace counts for this CodeRun at
  // all (`namespace_change_counts`). False for a CodeRun whose record carries
  // no such counts — those CodeRuns have no Variables/Functions/Handles counts
  // to read, which is a different fact from having recorded all-zero counts.
  // This field names the recording fact, not the content: a caller reads it to
  // decide whether an empty `changes` array means "recorded as changing
  // nothing" or "not known", never by inspecting `changes.length` alone.
  namespaceChangesRecorded: boolean;
};

// `foldSilentFlowCodeRuns` replaces a run of two or more consecutive
// `ChannelFlowCodeRunDetailRow`s recording no change with exactly one of these.
// `kind` stays "code_run" — folding is a rendering state of the row, not a
// separate row kind.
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

// The single row-prop contract every consumer of the merged flow renders from.
// Rows arrive already built and already ordered by recorded time — this domain
// takes them as props and never fetches.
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

// Where a row goes when it is activated. Two shapes, because a flow row names
// two kinds of thing and only one of them is an item:
//
//  - `focus` is one item's own detail, carried in the single overlay layer. A
//    CodeRun and a committed event firing are items.
//  - `context` is a Context, which is a scope rather than an item: it has no
//    detail kind and never gets one. Arriving means moving there — that
//    Context's own overview — not opening a layer over where the reader already
//    was.
//
// Both are URL-addressable, so an activated row is linkable, survives a reload
// and is reached by Back.
export type FlowRowDestination =
  | { kind: "focus"; focus: ContextFocus; codeRun?: DashboardCodeRunRefOutput }
  | { kind: "context"; contextId: string };

// The single mapping from a row to a destination. No renderer decides it and no
// host re-derives it: a row is activatable exactly when this returns a
// destination, and the `null` return IS the "this row goes nowhere" state — it
// is what makes a row render as not-a-control rather than as a control that
// does nothing.
//
// The three message-shaped kinds return null because the card already renders
// its whole recorded payload — an interaction's permissions and execution
// boundary included — and no read returns more about one than the row holds. A
// folded row returns null because it names no single entity: it stands in for N
// of them, which is the whole point of folding.
export function flowRowDestination(row: ChannelFlowRow): FlowRowDestination | null {
  if (row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply") {
    return null;
  }
  // "Created Context X" names Context X, so that is where activating it goes.
  // Nothing is substituted for the Context, and no focus kind is invented to
  // hold a scope.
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

// "Silent" means *recorded* as having changed nothing — an empty `changes`
// array only counts once `namespaceChangesRecorded` confirms the Variables /
// Functions / Handles classes were actually read, not merely that operations
// happened to be empty too. A CodeRun whose namespace counts were never
// recorded is not silent; it is unknown, and folding it in would assert a fact
// ("changed nothing") the runtime never recorded. Failed, interrupted, or
// active CodeRuns are also never silent.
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

// Folds only a genuine run — two or more consecutive silent CodeRuns. A single
// isolated silent CodeRun is not consecutive, so it keeps rendering on its own
// row, still stating that nothing changed.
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

// Groups every `event_firing` row whose own subscription is a bare
// fixed-interval timer (`ChannelFlowEventFiringDetailRow.cadence`) by
// `subscriptionId` and collapses each group of two or more into one
// `ChannelFlowFoldedEventFiringsRow` stating the group's real count and span.
// A lone fire of a cadence subscription, and every fire of a `cron`, `webhook`
// or `file` subscription (`cadence: false`) — each a distinct real occurrence a
// reader may be hunting for, never a restatement of the same interval — is left
// exactly as it arrived, still its own row.
//
// Unlike `foldSilentFlowCodeRuns`, a group's members do not need to be
// consecutive: an unrelated message or spawn row landing between two fires of
// the same heartbeat subscription must not let the second fire escape folding
// just because something else happened to interleave. The rows this function
// returns are re-sorted by recorded time afterwards, since a folded row
// replaces several original positions with one.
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

function firstErrorLine(error: string | null | undefined): string | null {
  if (error == null) {
    return null;
  }
  for (const line of error.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (trimmed !== "") {
      return trimmed;
    }
  }
  return null;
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
  const externalOperations = codeRun.operations.filter((operation) => operation.external_effect).length;
  const internalOperations = codeRun.operations.length - externalOperations;
  if (internalOperations > 0) {
    changes.push({ changeClass: "calls", count: internalOperations });
  }
  if (externalOperations > 0) {
    changes.push({ changeClass: "operations", count: externalOperations });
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
    errorSummary: firstErrorLine(codeRun.error),
    executionMs: codeRun.execution_ms ?? null,
    groupDurationMs: item.group_duration_ms ?? null,
    status: codeRun.status,
    origin: codeRun.origin,
    wakeKind: codeRun.wake_kind,
    changes,
    namespaceChangesRecorded: counts !== null,
  };
}

// The one place density decides what is visible.
//
// `conversation_only` is the exchange: what was said, what needs a decision,
// and the Contexts this one spawned. Nothing the system did on its own belongs
// here — neither a CodeRun, which is execution, nor a subscription firing,
// which is the clock or an inbox, not a correspondent. A firing that genuinely
// needs a reader arrives as a decision, and a decision is already in this
// density on its own account.
//
// `full_activity` states everything (excluding maintenance CodeRuns), folding
// only what would repeat: a run of CodeRuns that changed nothing, and a
// fixed-interval subscription's repeated fires.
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
