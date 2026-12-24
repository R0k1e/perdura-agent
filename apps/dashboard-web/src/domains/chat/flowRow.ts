import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import type { OperationOutcomeOutput } from "@/generated/ui/schemas";
import type { ContextFocus } from "@/app/contextTarget";
import type { DashboardCodeRunRefOutput } from "@/generated/ui/schemas";

// Two positions on one axis, not two modes. View-only: never carried in the URL,
// never persisted across sessions: every visit opens in conversation-only.
export type FlowDensity = "conversation_only" | "full_activity";

export const FLOW_DENSITY_CONVERSATION_ONLY: FlowDensity = "conversation_only";
export const FLOW_DENSITY_FULL_ACTIVITY: FlowDensity = "full_activity";

// Frozen for the whole plan before any wave started (plan §"Parallel execution").
// No agent, including this one, may add, remove or rename a member.
export type FlowRowKind =
  | "message"
  | "interaction"
  | "interaction_reply"
  | "spawn"
  | "event_firing";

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
): ChannelFlowMessageShapedRow {
  const kind = messageFlowRowKind(event);
  if (kind === "interaction") {
    return { kind: "interaction", event };
  }
  if (kind === "interaction_reply") {
    return { kind: "interaction_reply", event };
  }
  return { kind: "message", event };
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
};

export type ChannelFlowInteractionRow = {
  kind: "interaction";
  event: ChannelChatEventViewModel;
};

export type ChannelFlowInteractionReplyRow = {
  kind: "interaction_reply";
  event: ChannelChatEventViewModel;
};

export type ChannelFlowMessageShapedRow =
  | ChannelFlowMessageRow
  | ChannelFlowInteractionRow
  | ChannelFlowInteractionReplyRow;

// A Task spawning another Task. `originatingCodeRunId` is the CodeRun that issued the
// spawn, when one is known — absent for a spawn recorded without one, exactly like `ChannelChatEventViewModel.originatingCodeRunId`.
export type ChannelFlowSpawnRow = {
  kind: "spawn";
  id: string;
  sentAt: number;
  sentAtLabel: string;
  spawnedContextId: string;
  spawnedContextLabel: string;
  originatingCodeRun: DashboardCodeRunRefOutput | null;
};

// A committed event fire, reaching the flow at the moment it fired (single-authority
// table: "Event firing | not shown anywhere | a flow row | new position"). It is
// interaction, not execution detail, so it renders in both densities.
//
// A single recorded firing, not yet folded into a recurring subscription's run.
export type ChannelFlowEventFiringDetailRow = {
  kind: "event_firing";
  folded: false;
  id: string;
  // `EventFiredView.activity_id` — this one fire's own identity, and the id its
  // detail focus is addressed by. Its own field rather than a substring of
  // `id`: the row id is a rendering key this domain composes, and re-parsing an
  // identity back out of a composed key is how the two come apart.
  activityId: string;
  sentAt: number;
  sentAtLabel: string;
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
// exactly one of these, carrying the group's real count and span — the same
// count-and-span guarantee a collapsed Timeline mark gives
// (`groupRecurringFirings`, `src/domains/timeline/Timeline.tsx`). `kind` stays
// "event_firing": folding is a rendering state of the row,
// not another row kind.
export type ChannelFlowFoldedEventFiringsRow = {
  kind: "event_firing";
  folded: true;
  id: string;
  // The group's most recent fire — where the folded row sits in the flow's
  // recorded-time order.
  sentAt: number;
  sentAtLabel: string;
  subscriptionId: string;
  subscriptionLabel: string;
  foldedFiringCount: number;
  // The group's earliest fire, so the folded row can state the span it
  // stands in for ("N times, <start> – <end>") rather than only its own
  // instant.
  spanStartAt: number;
  spanStartAtLabel: string;
};

export type ChannelFlowEventFiringRow =
  | ChannelFlowEventFiringDetailRow
  | ChannelFlowFoldedEventFiringsRow;

// The single row-prop contract every consumer of the merged flow renders from.
// Rows arrive already built and already ordered by recorded time — this domain
// takes them as props and never fetches: see `ChannelFlow`'s own doc comment.
export type ChannelFlowRow =
  | ChannelFlowMessageShapedRow
  | ChannelFlowSpawnRow
  | ChannelFlowEventFiringRow;

export function flowRowSentAt(row: ChannelFlowRow): number {
  if (row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply") {
    return row.event.sentAt;
  }
  return row.sentAt;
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
//  - `focus` is one item's own detail, carried in the single overlay
//    layer. A committed fire is an item.
//  - `task` is a Task, which is a scope rather than an item: it has no detail
//    kind and never gets one. Arriving means moving there — that Task's own
//    overview — not opening a layer over where the reader already was.
//
// Both are URL-addressable, so an activated row is linkable, survives a reload
// and is reached by Back. There is deliberately no second, chat-private
// addressing scheme: a panel the URL cannot name is exactly the defect this
// closes.
export type FlowRowDestination =
  | { kind: "focus"; focus: ContextFocus }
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
  // "Spawned Task X" names Task X, so that is where activating it goes. Nothing
  // is substituted for the Task — translating it into one of its CodeRuns, Work
  // Items or files would open something the reader did not ask for — and no
  // focus kind is invented to hold a scope.
  if (row.kind === "spawn") {
    return { kind: "context", contextId: row.spawnedContextId };
  }
  return row.folded
    ? null
    : { kind: "focus", focus: { kind: "event", eventId: row.subscriptionId, activityId: row.activityId } };
}

// Groups every `event_firing` row whose own subscription is a bare
// fixed-interval timer (`ChannelFlowEventFiringDetailRow.cadence`) by
// `subscriptionId` and collapses each group of two or more into one
// `ChannelFlowFoldedEventFiringsRow` stating the group's real count and span.
// A lone fire of a cadence subscription, and every fire of a `cron`,
// `webhook` or `file` subscription (`cadence: false`) — each a distinct real
// occurrence a reader may be hunting for, never a restatement of the same
// interval — is left exactly as it arrived, still its own row.
//
// A group's members do not need to be consecutive: an unrelated message or spawn row landing between two fires of
// the same heartbeat subscription must not let the second fire escape
// folding just because something else happened to interleave. The rows this
// function returns are re-sorted by recorded time afterwards, since a folded
// row replaces several original positions with one.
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
      subscriptionId: last.subscriptionId,
      subscriptionLabel: last.subscriptionLabel,
      foldedFiringCount: sorted.length,
      spanStartAt: first.sentAt,
      spanStartAtLabel: first.sentAtLabel,
    });
  }
  return resolved.sort((left, right) => flowRowSentAt(left) - flowRowSentAt(right));
}

// The one place density decides what is visible.
//
// Conversation-only leaves out every `event_firing` row; full activity states
// them, folding a fixed-interval subscription's repeated fires into one row.
//
// Rows stay ordered by whatever order they already carry — this function does
// not re-sort beyond what `foldCadenceFlowEventFirings` itself does, because
// ordering is otherwise the merge's responsibility, not the density filter's.
// The two ends of one axis, named by what a reader came for.
//
// `conversation_only` is the exchange: what was said, what needs a decision,
// and the Tasks this one spawned. Nothing the system did on its own belongs
// here — not a subscription firing, which is the clock or an inbox, not a correspondent. The prototype this surface
// was drawn from put firings in this density on the grounds that they are
// "the times it came to you unprompted"; a reader who used it found that
// wrong, and they are right: a cron reaching its hour is not the system
// addressing anyone. A firing that genuinely needs a reader arrives as a
// decision, and a decision is already in this density on its own account.
//
// `full_activity` states everything, folding only a fixed-interval
// subscription's repeated fires.
export function filterFlowRowsByDensity(
  rows: readonly ChannelFlowRow[],
  density: FlowDensity,
): ChannelFlowRow[] {
  if (density === "full_activity") {
    return foldCadenceFlowEventFirings(rows);
  }
  return rows.filter((row) => row.kind !== "event_firing");
}
