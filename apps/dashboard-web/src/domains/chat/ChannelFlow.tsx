import { Cluster, Grid, Inline, Row, Stack } from "@/primitives/StyleUtilities";
import type { InteractionContext } from "./InteractionCards";
import type { DashboardStepRefOutput } from "@/generated/ui/schemas";
import { memo, useCallback, useMemo, useState, type ReactNode } from "react";
import type { VirtualItem } from "@tanstack/react-virtual";
import {
  buildThreadRowIndex,
  isFoldedMessage,
  type ApprovalChecklists,
  renderMessageThreadRow,
  type ThreadRowContext,
} from "./ChannelThread";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import { processingIndicatorLabel, type ChannelProcessingState } from "./channelProcessingState";
import { FlowDensitySwitch } from "./FlowDensitySwitch";
import { FlowEventFiringRow } from "./FlowEventFiringRow";
import {
  filterFlowRowsByDensity,
  flowRowDestination,
  flowRowId,
  FLOW_DENSITY_CONVERSATION_ONLY,
  type ChannelFlowRow,
  type FlowDensity,
  type FlowRowDestination,
} from "./flowRow";
import { FlowRowRetentionContext } from "./flowRowRetention";
import { FlowSpawnRow } from "./FlowSpawnRow";
import { FlowStepRow } from "./FlowStepRow";
import { t } from "@/infra/i18n/t";
import { formatMeasuredWallTime, isFailedStepStatus } from "@/domains/workbench/format";
import { StepGroupHead, stepGroupStatus } from "@/domains/workbench/StepGroup";
import type { ChannelFlowStepRow } from "./flowRow";


/**
 * One row of the flow's window (LCR-EVERY-ROW-KIND-IS-ONE-ITEM): a Message, an interaction request or reply,
 * a spawn, an event firing, a single Step or a folded run of Steps (`row`); the
 * header of a run of Steps (`group_head`); and, while that run is open, each of
 * its Steps (`group_step`). A collapsed run is its header alone, and an open run
 * of thousands of Steps is as many rows, windowed like any other.
 */
export type FlowItem =
  | { kind: "row"; key: string; row: ChannelFlowRow }
  | {
      kind: "group_head";
      key: string;
      open: boolean;
      rows: readonly ChannelFlowStepRow[];
    }
  | {
      kind: "group_step";
      key: string;
      // True when this Step has a following Step in its run, so `FlowStepRow`
      // draws its trailing connector line.
      connectsToNextRow: boolean;
      row: ChannelFlowStepRow;
    };

/**
 * The flow's rows as its window draws them, with the lookups that find a row
 * in the conversation rather than among mounted elements.
 */
export type FlowModel = Readonly<{
  items: readonly FlowItem[];
  indexByKey: ReadonlyMap<string, number>;
  indexByMessageId: ReadonlyMap<string, number>;
  requests: Map<string, ChannelChatEventViewModel>;
  responsesByRequest: Map<string, ChannelChatEventViewModel[]>;
  approvalChecklists: ApprovalChecklists;
}>;

/**
 * The one derivation of the flow's items: the density filter and Step grouping
 * decide which rows exist (`filterFlowRowsByDensity`, `groupAdjacentStepRows`),
 * and the open runs decide which of their Steps are rows of their own. A
 * response folded into an earlier one draws nothing, so it is no item.
 */
export function buildFlowModel(
  rows: readonly ChannelFlowRow[],
  density: FlowDensity,
  openGroupIds: ReadonlySet<string>,
): FlowModel {
  const messageEvents = rows.flatMap((row) =>
    row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply"
      ? [row.event]
      : [],
  );
  const { requests, responsesByRequest, approvalChecklists } = buildThreadRowIndex(messageEvents);
  const items: FlowItem[] = [];
  for (const group of groupAdjacentStepRows(filterFlowRowsByDensity(rows, density))) {
    if (group.kind === "row") {
      if (
        (group.row.kind === "message" ||
          group.row.kind === "interaction" ||
          group.row.kind === "interaction_reply") &&
        isFoldedMessage(group.row.event, responsesByRequest, approvalChecklists)
      ) {
        continue;
      }
      items.push({ kind: "row", key: flowRowId(group.row), row: group.row });
      continue;
    }
    const open = openGroupIds.has(group.id);
    items.push({ kind: "group_head", key: group.id, open, rows: group.rows });
    if (open) {
      group.rows.forEach((row, index) => {
        items.push({
          kind: "group_step",
          key: flowRowId(row),
          connectsToNextRow: index < group.rows.length - 1,
          row,
        });
      });
    }
  }
  const indexByKey = new Map<string, number>();
  const indexByMessageId = new Map<string, number>();
  items.forEach((item, index) => {
    indexByKey.set(item.key, index);
    if (
      item.kind === "row" &&
      (item.row.kind === "message" ||
        item.row.kind === "interaction" ||
        item.row.kind === "interaction_reply")
    ) {
      indexByMessageId.set(item.row.event.messageId, index);
      // A settled approval's request has no row of its own: a jump to it lands on its decision.
      const answered = item.row.event.interactionResponse === null ? null : item.row.event.replyToMessageId;
      if (answered !== null) indexByMessageId.set(answered, index);
    }
  });
  return { items, indexByKey, indexByMessageId, requests, responsesByRequest, approvalChecklists };
}

/**
 * The window a host draws the flow through: which items are mounted and where,
 * from the host's one virtualizer (`ChannelChatSurface`). `model` is built by
 * the host from the same rows, density and open runs this component is given.
 */
export type FlowWindow = Readonly<{
  measureElement: (element: Element | null) => void;
  model: FlowModel;
  onRetainRow: (itemKey: string, retained: boolean) => void;
  scrollMargin: number;
  totalSize: number;
  virtualItems: readonly VirtualItem[];
  windowRef: (node: HTMLDivElement | null) => void;
}>;

const NO_OPEN_GROUPS: ReadonlySet<string> = new Set();

/**
 * The flow: today's chat page (`ChannelThread`) is now one density of this
 * single component, not a separate page. `conversation only` (the default)
 * renders exactly what `ChannelThread` renders — the same `message`,
 * `interaction` and `interaction_reply` rows, through the identical exported
 * helpers (`renderMessageThreadRow`, `buildThreadRowIndex`) so the DOM a reader
 * familiar with the old page sees does not change — plus `spawn` and
 * `event_firing` rows, which are new content, not a change to existing content.
 * `full activity` interleaves `step` rows into the same list, ordered by
 * recorded time.
 *
 * `rows` arrives already merged and already ordered by recorded time; this
 * component fetches nothing and does not re-sort — merging the two streams is
 * the caller's job (plan §"Owners": "the browser owns the merge", where
 * "browser" here means the data-fetching layer above this presentational one,
 * not this file).
 *
 * Given a `window`, it mounts only the items the window holds, each at the
 * offset the window gives it. Without one it draws every item in order.
 */
// Memoized: its rows change only when the conversation does, so a host that
// re-renders for anything else (the composer's own keystrokes among them) does
// not re-render every row it holds.
export const ChannelFlow = memo(function ChannelFlow({
  rows,
  interactionContext,
  density: controlledDensity,
  hideOwnDensitySwitch,
  onJumpToOriginatingStep,
  onJumpToReceivingStep,
  onJumpToWorkItem,
  onJumpToSenderFile,
  onJumpToSenderContext,
  onOpenReplyThread,
  onReplyMessage,
  onOpenDestination,
  onToggleGroup: controlledToggleGroup,
  openGroupIds: controlledOpenGroupIds,
  canReply = false,
  processingState = "idle",
  unread,
  window: flowWindow,
  afterMessages,
}: {
  rows: ChannelFlowRow[];
  interactionContext?: InteractionContext;
  // A host that has moved the switch itself elsewhere (`ChannelChatSurface`
  // mounts `FlowDensitySwitch` in its shared head's actions slot instead of
  // here, its only production caller) hands the density it is displaying
  // back in through this prop and renders the switch itself; this component
  // then filters by the value it is given rather than one it owns. Left out,
  // this component keeps its own uncontrolled state — still real, exercised
  // directly by this file's own tests even though every current production
  // caller passes a controlled `density`.
  density?: FlowDensity;
  // Set by the same host, once it draws the switch itself, so this component
  // does not draw a second one beside it. Required, not defaulted: there is
  // no reading of "own no switch" that is right for a caller that never said
  // whether it drew one — the one production host that renders this
  // component always states its own answer explicitly, and a case that wants
  // this component's own switch (every case that does not call
  // `pressDensitySwitch` on some other element) states `false` just as
  // explicitly.
  hideOwnDensitySwitch: boolean;
  onJumpToOriginatingStep?: (step: DashboardStepRefOutput) => void;
  onJumpToReceivingStep?: (step: DashboardStepRefOutput) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  onJumpToSenderFile?: (origin: DashboardStepRefOutput, workdirPath: string) => void;
  onJumpToSenderContext?: (contextId: string) => void;
  onOpenReplyThread?: (messageId: string) => void;
  onReplyMessage?: (event: ChannelChatEventViewModel) => void;
  // Reaches whatever the activated row named. It takes the destination itself,
  // not a Step id: a Step-id-shaped parameter can address exactly one of the six
  // row kinds, which is why five of them had no openable form at all. Which
  // destination a row names — one item's detail, or the Task it names — is
  // decided once, by `flowRowDestination` (flowRow.ts), never here and never by
  // a host.
  //
  // A host that leaves this out is a host that cannot reach any of them; every
  // row then renders as not activatable rather than as a control that does
  // nothing.
  onOpenDestination?: (destination: FlowRowDestination) => void;
  // Which runs of Steps are open, and the request to open or close one. The
  // same controlled-or-own pairing as `density`: the one production host keeps
  // them per conversation (`ChannelChatSurface`), so a run stays open while its
  // header is out of the window and when the reader comes back to it.
  onToggleGroup?: (groupId: string) => void;
  openGroupIds?: ReadonlySet<string>;
  canReply?: boolean;
  // Whether the composer is mid-send or the agent is actively working — the
  // caller (`ChannelChatSurface`) derives this from live state and hands it
  // down so the header line can show it; this component decides nothing about
  // *when* it applies, only whether the derived state maps to visible copy.
  processingState?: ChannelProcessingState;
  // Where the reader's unread Messages began when they arrived (the divider), and
  // the first Message still unread now (the markers).
  unread?: FlowUnread;
  window?: FlowWindow;
  // Drawn inside the item of each named Message's row, after the row, so a
  // note moves and is measured with its Message.
  afterMessages?: ReadonlyMap<string, readonly ReactNode[]>;
}) {
  const [internalDensity, setInternalDensity] = useState<FlowDensity>(
    FLOW_DENSITY_CONVERSATION_ONLY,
  );
  const [internalOpenGroupIds, setInternalOpenGroupIds] =
    useState<ReadonlySet<string>>(NO_OPEN_GROUPS);
  const density = controlledDensity ?? internalDensity;
  const openGroupIds = controlledOpenGroupIds ?? internalOpenGroupIds;
  const toggleOwnGroup = useCallback((groupId: string) => {
    setInternalOpenGroupIds((current) => toggledGroupIds(current, groupId));
  }, []);
  const onToggleGroup = controlledToggleGroup ?? toggleOwnGroup;
  const ownModel = useMemo(
    () => (flowWindow === undefined ? buildFlowModel(rows, density, openGroupIds) : null),
    [density, flowWindow, openGroupIds, rows],
  );
  const model = flowWindow?.model ?? ownModel;
  const processingCopy = processingIndicatorLabel(processingState);
  const context = useMemo<ThreadRowContext | null>(
    () =>
      model === null
        ? null
        : {
            interactionContext,
            onJumpToOriginatingStep,
            onJumpToReceivingStep,
            onJumpToWorkItem,
            onJumpToSenderFile,
            onJumpToSenderContext,
            onOpenReplyThread,
            onReplyMessage,
            canReply,
            requests: model.requests,
            responsesByRequest: model.responsesByRequest,
            approvalChecklists: model.approvalChecklists,
          },
    [
      canReply,
      interactionContext,
      model,
      onJumpToOriginatingStep,
      onJumpToReceivingStep,
      onJumpToSenderFile,
      onJumpToSenderContext,
      onJumpToWorkItem,
      onOpenReplyThread,
      onReplyMessage,
    ],
  );
  // Nothing to draw here at all once the switch has moved to the head and
  // there is no processing indicator either — an empty sticky bar would still
  // reserve its own `padding-bottom`, one more band above the thread the head
  // redesign exists to remove (see `ChannelChatSurface.tsx`'s shared head).
  const showDensityControl = !hideOwnDensitySwitch || processingCopy !== null;
  if (model === null || context === null) {
    return null;
  }
  const setSize = model.items.length;
  const boundaryIndex = unread?.boundaryMessageId == null ? undefined : model.indexByMessageId.get(unread.boundaryMessageId);
  const unreadIndex = unread?.firstUnreadMessageId == null ? undefined : model.indexByMessageId.get(unread.firstUnreadMessageId);
  const unreadAt = (index: number) => isUnreadItem(model.items[index], index, unreadIndex);
  const afterByIndex = new Map<number, ReactNode[]>();
  for (const [messageId, content] of afterMessages ?? []) {
    const index = model.indexByMessageId.get(messageId);
    if (index !== undefined) afterByIndex.set(index, [...(afterByIndex.get(index) ?? []), ...content]);
  }
  const afterAt = (index: number) => afterByIndex.get(index);
  return (
    <Stack gap="normal" className="chat-flow">
      {showDensityControl ? (
        <Cluster wrap="nowrap" gap="normal" className="flow-density-control">
          {hideOwnDensitySwitch ? null : (
            <FlowDensitySwitch density={density} onDensityChange={setInternalDensity} />
          )}
          {processingCopy === null ? null : (
            <Inline align="center" gap="normal"
              aria-live="polite"
              className={`perdura-text-metadata perdura-text-semibold ${`agent-processing-indicator is-${processingState}`}`}
              role="status"
            >
              <span>{processingCopy}</span>
            </Inline>
          )}
        </Cluster>
      ) : null}
      <Grid columns="single" gap="tight" className="chat-thread-list" data-flow-density={density}>
        {flowWindow === undefined ? (
          <div className="chat-flow-window" role="feed">
            {model.items.map((item, index) => (
              <FlowItemView
                context={context}
                index={index}
                item={item}
                key={item.key}
                unreadCount={index === boundaryIndex ? unread?.count : undefined}
                onOpenDestination={onOpenDestination}
                onToggleGroup={onToggleGroup}
                setSize={setSize}
                unread={unreadAt(index)}
                after={afterAt(index)}
              />
            ))}
          </div>
        ) : (
          <div
            className="chat-flow-window is-windowed"
            ref={flowWindow.windowRef}
            role="feed"
            style={{ height: `${flowWindow.totalSize}px` }}
          >
            {flowWindow.virtualItems.map((virtualItem) => {
              const item = model.items[virtualItem.index];
              return item === undefined ? null : (
                <FlowItemView
                  context={context}
                  index={virtualItem.index}
                  item={item}
                  key={item.key}
                  measureElement={flowWindow.measureElement}
                  unreadCount={virtualItem.index === boundaryIndex ? unread?.count : undefined}
                  offset={virtualItem.start - flowWindow.scrollMargin}
                  onOpenDestination={onOpenDestination}
                  onRetainRow={flowWindow.onRetainRow}
                  onToggleGroup={onToggleGroup}
                  setSize={setSize}
                  unread={unreadAt(virtualItem.index)}
                  after={afterAt(virtualItem.index)}
                />
              );
            })}
          </div>
        )}
      </Grid>
    </Stack>
  );
});

export type FlowUnread = Readonly<{ boundaryMessageId: string | null; count: number; firstUnreadMessageId: string | null }>;

/** A note the conversation draws after one Message's row, or after its newest row while that Message is not drawn. */
export type FlowNote = Readonly<{ key: string; afterMessageId: string | null; content: ReactNode }>;

// A Message another participant sent, at or after the first one still unread.
function isUnreadItem(item: FlowItem | undefined, index: number, unreadIndex: number | undefined): boolean {
  return unreadIndex !== undefined && index >= unreadIndex && item?.kind === "row"
    && (item.row.kind === "message" || item.row.kind === "interaction") && item.row.event.kind !== "user";
}

/** The open runs once the reader has opened or closed `groupId`. */
export function toggledGroupIds(
  current: ReadonlySet<string>,
  groupId: string,
): ReadonlySet<string> {
  const next = new Set(current);
  if (next.has(groupId)) {
    next.delete(groupId);
  } else {
    next.add(groupId);
  }
  return next;
}

const FLOW_ITEM_CLASS_NAME: Readonly<Record<FlowItem["kind"], string>> = {
  row: "chat-flow-item",
  group_head: "chat-flow-item chat-flow-item--group-head",
  group_step: "chat-flow-item chat-flow-item--group-step",
};

// One item's box: its position among every loaded item (`aria-posinset` over
// `aria-setsize`), so a row outside the window still has a place a reader can
// be told about, and, inside a window, the offset it is drawn at and the
// measurement its height is kept by.
const FlowItemView = memo(function FlowItemView({
  context,
  index,
  item,
  measureElement,
  unreadCount,
  offset,
  onOpenDestination,
  onRetainRow,
  onToggleGroup,
  setSize,
  unread,
  after,
}: {
  after?: ReactNode;
  context: ThreadRowContext;
  index: number;
  item: FlowItem;
  measureElement?: (element: Element | null) => void;
  unreadCount: number | undefined;
  offset?: number;
  onOpenDestination?: (destination: FlowRowDestination) => void;
  onRetainRow?: (itemKey: string, retained: boolean) => void;
  onToggleGroup: (groupId: string) => void;
  setSize: number;
  unread: boolean;
}) {
  const retain = useMemo(
    () =>
      onRetainRow === undefined
        ? null
        : (retained: boolean) => onRetainRow(item.key, retained),
    [item.key, onRetainRow],
  );
  const isLast = index === setSize - 1;
  const className = `${FLOW_ITEM_CLASS_NAME[item.kind]}${
    item.kind === "group_head" && item.open ? " is-open" : ""
  }${item.kind === "group_step" && !item.connectsToNextRow ? " is-run-last" : ""}${
    isLast ? " is-flow-last" : ""
  }${unread ? " is-unread" : ""}`;
  return (
    <div
      aria-posinset={index + 1}
      aria-setsize={setSize}
      className={className}
      data-flow-item-key={item.key}
      data-index={measureElement === undefined ? undefined : index}
      ref={measureElement}
      role="article"
      style={offset === undefined ? undefined : { transform: `translateY(${offset}px)` }}
    >
      {unreadCount !== undefined && unreadCount > 0 ? <Row align="center" gap="normal" className="perdura-text-label perdura-text-semibold chat-flow-new-messages" role="separator"><span>{t("chat.flow.newMessages", { count: unreadCount })}</span></Row> : null}
      <FlowItemContent
        context={context}
        item={item}
        onOpenDestination={onOpenDestination}
        onToggleGroup={onToggleGroup}
        retain={retain}
      />
      {after}
    </div>
  );
});

// What an item draws, apart from where: the window moves a row's box as the
// rows above it are measured, and that must not rebuild the row inside it.
const FlowItemContent = memo(function FlowItemContent({
  context,
  item,
  onOpenDestination,
  onToggleGroup,
  retain,
}: {
  context: ThreadRowContext;
  item: FlowItem;
  onOpenDestination?: (destination: FlowRowDestination) => void;
  onToggleGroup: (groupId: string) => void;
  retain: ((retained: boolean) => void) | null;
}) {
  return (
    <FlowRowRetentionContext.Provider value={retain}>
      {item.kind === "group_head" ? (
        <StepGroupHead
          className="flow-step-cluster"
          count={item.rows.length}
          metaText={stepClusterMetaText(item.rows)}
          onToggle={() => onToggleGroup(item.key)}
          open={item.open}
          status={stepClusterStatus(item.rows)}
        />
      ) : item.kind === "group_step" ? (
        <div className="flow-step-cluster-segment">
          <FlowRow
            connectsToNextRow={item.connectsToNextRow}
            context={context}
            onOpenDestination={onOpenDestination}
            row={item.row}
          />
        </div>
      ) : (
        <FlowRow context={context} onOpenDestination={onOpenDestination} row={item.row} />
      )}
    </FlowRowRetentionContext.Provider>
  );
});

type GroupedFlowRow =
  | { kind: "row"; row: ChannelFlowRow }
  | { kind: "step_cluster"; id: string; rows: ChannelFlowStepRow[] };

function groupAdjacentStepRows(rows: readonly ChannelFlowRow[]): GroupedFlowRow[] {
  const groups: GroupedFlowRow[] = [];
  let stepRun: ChannelFlowStepRow[] = [];
  const flush = () => {
    if (stepRun.length === 1) {
      groups.push({ kind: "row", row: stepRun[0]! });
    } else if (stepRun.length > 1) {
      groups.push({ kind: "step_cluster", id: `step-cluster:${flowRowId(stepRun[0]!)}`, rows: stepRun });
    }
    stepRun = [];
  };
  for (const row of rows) {
    if (row.kind === "step") {
      stepRun.push(row);
      continue;
    }
    flush();
    groups.push({ kind: "row", row });
  }
  flush();
  return groups;
}

// A run's aggregate status (`StepGroup`'s own header glyph): "bad" the
// instant any Step it holds recorded a failure, "ok" otherwise. A folded run
// (`ChannelFlowFoldedStepsRow`) carries no `status` of its own — it exists
// precisely because every Step it stands in for recorded no change, and a
// Step that failed is never folded — so it is read as non-failing here.
function stepClusterStatus(rows: readonly ChannelFlowStepRow[]) {
  return stepGroupStatus(rows.some((row) => !row.folded && isFailedStepStatus(row.status)));
}

// A run's right-aligned header meta: total measured duration across every
// Step it holds (a folded row and a Step recorded before `executionMs`
// existed both contribute nothing, the same "skip what was never measured"
// rule `formatMeasuredWallTime`'s own callers already apply elsewhere), then the
// run's own timestamp — its first Step's recorded `sentAtLabel`, the instant
// the run itself began.
function stepClusterMetaText(rows: readonly ChannelFlowStepRow[]): string {
  const totalMs = rows.reduce(
    (sum, row) => sum + (row.folded ? 0 : (row.executionMs ?? 0)),
    0,
  );
  const firstRow = rows[0];
  const time = firstRow === undefined ? "" : firstRow.sentAtLabel;
  return t("chat.flow.step.groupMeta", { duration: formatMeasuredWallTime(totalMs), time });
}

// The one place a row's destination is looked up. Each renderer receives an
// already-bound "activate me" or nothing at all, so no renderer knows what its
// kind maps to and none can disagree with `flowRowDestination`.
function FlowRow({
  connectsToNextRow = false,
  context,
  onOpenDestination,
  row,
}: {
  // True when this row shares a run with a following row (see
  // `groupAdjacentStepRows`), so `FlowStepRow` knows whether to draw its
  // trailing connector line. Irrelevant to every row kind but `step`.
  connectsToNextRow?: boolean;
  context: ThreadRowContext;
  onOpenDestination?: (destination: FlowRowDestination) => void;
  row: ChannelFlowRow;
}): ReactNode {
  const destination = flowRowDestination(row);
  const activate =
    destination === null || onOpenDestination === undefined
      ? undefined
      : () => onOpenDestination(destination);
  if (row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply") {
    return renderMessageThreadRow(row.event, context);
  }
  if (row.kind === "spawn") {
    return <FlowSpawnRow onOpenSpawnedContext={activate} row={row} />;
  }
  if (row.kind === "event_firing") {
    return <FlowEventFiringRow onOpenDetail={activate} row={row} />;
  }
  return <FlowStepRow connectsToNextRow={connectsToNextRow} onOpenDetail={activate} row={row} />;
}
