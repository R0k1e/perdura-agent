import { Cluster, Grid, Inline, Row, Stack } from "@/primitives/StyleUtilities";
import type { InteractionContext } from "./InteractionCards";
import type { DashboardCodeRunRefOutput } from "@/generated/ui/schemas";
import { memo, useMemo, useState, type ReactNode } from "react";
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
import { t } from "@/infra/i18n/t";


/**
 * One row of the flow's window (LCR-EVERY-ROW-KIND-IS-ONE-ITEM): a Message, an
 * interaction request or reply, a spawn or an event firing.
 */
export type FlowItem = Readonly<{ key: string; row: ChannelFlowRow }>;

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
 * The one derivation of the flow's items: the density filter decides which rows
 * exist (`filterFlowRowsByDensity`). A response folded into an earlier one draws
 * nothing, so it is no item.
 */
export function buildFlowModel(rows: readonly ChannelFlowRow[], density: FlowDensity): FlowModel {
  const messageEvents = rows.flatMap((row) =>
    row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply"
      ? [row.event]
      : [],
  );
  const { requests, responsesByRequest, approvalChecklists } = buildThreadRowIndex(messageEvents);
  const items: FlowItem[] = [];
  for (const row of filterFlowRowsByDensity(rows, density)) {
    if (
      (row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply") &&
      isFoldedMessage(row.event, responsesByRequest, approvalChecklists)
    ) {
      continue;
    }
    items.push({ key: flowRowId(row), row });
  }
  const indexByKey = new Map<string, number>();
  const indexByMessageId = new Map<string, number>();
  items.forEach(({ key, row }, index) => {
    indexByKey.set(key, index);
    if (row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply") {
      indexByMessageId.set(row.event.messageId, index);
      // A settled approval's request has no row of its own: a jump to it lands on its decision.
      const answered = row.event.interactionResponse === null ? null : row.event.replyToMessageId;
      if (answered !== null) indexByMessageId.set(answered, index);
    }
  });
  return { items, indexByKey, indexByMessageId, requests, responsesByRequest, approvalChecklists };
}

/**
 * The window a host draws the flow through: which items are mounted and where,
 * from the host's one virtualizer (`ChannelChatSurface`). `model` is built by
 * the host from the same rows and density this component is given.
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

/**
 * The flow: today's chat page (`ChannelThread`) is now one density of this
 * single component, not a separate page. `conversation only` (the default)
 * renders exactly what `ChannelThread` renders — the same `message`,
 * `interaction` and `interaction_reply` rows, through the identical exported
 * helpers (`renderMessageThreadRow`, `buildThreadRowIndex`) so the DOM a reader
 * familiar with the old page sees does not change — plus `spawn` and
 * rows. `full activity` adds `event_firing` rows, ordered by recorded time.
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
  onJumpToOriginatingCodeRun,
  onOpenReceivingInference,
  onJumpToWorkItem,
  onJumpToSenderFile,
  onJumpToSenderContext,
  onOpenReplyThread,
  onReplyMessage,
  onOpenDestination,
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
  onJumpToOriginatingCodeRun?: (codeRun: DashboardCodeRunRefOutput) => void;
  onOpenReceivingInference?: (contextId: string, inferenceId: string) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  onJumpToSenderFile?: (origin: DashboardCodeRunRefOutput, workdirPath: string) => void;
  onJumpToSenderContext?: (contextId: string) => void;
  onOpenReplyThread?: (messageId: string) => void;
  onReplyMessage?: (event: ChannelChatEventViewModel) => void;
  // Reaches whatever the activated row named. It takes the destination itself,
  // because a row names one item's detail or a whole Task. Which
  // destination a row names — one item's detail, or the Task it names — is
  // decided once, by `flowRowDestination` (flowRow.ts), never here and never by
  // a host.
  //
  // A host that leaves this out is a host that cannot reach any of them; every
  // row then renders as not activatable rather than as a control that does
  // nothing.
  onOpenDestination?: (destination: FlowRowDestination) => void;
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
  const density = controlledDensity ?? internalDensity;
  const ownModel = useMemo(
    () => (flowWindow === undefined ? buildFlowModel(rows, density) : null),
    [density, flowWindow, rows],
  );
  const model = flowWindow?.model ?? ownModel;
  const processingCopy = processingIndicatorLabel(processingState);
  const context = useMemo<ThreadRowContext | null>(
    () =>
      model === null
        ? null
        : {
            interactionContext,
            onJumpToOriginatingCodeRun,
            onOpenReceivingInference,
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
      onJumpToOriginatingCodeRun,
      onOpenReceivingInference,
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
  return unreadIndex !== undefined && index >= unreadIndex && item !== undefined
    && (item.row.kind === "message" || item.row.kind === "interaction") && item.row.event.kind !== "user";
}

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
  const className = `chat-flow-item${isLast ? " is-flow-last" : ""}${unread ? " is-unread" : ""}`;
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
  retain,
}: {
  context: ThreadRowContext;
  item: FlowItem;
  onOpenDestination?: (destination: FlowRowDestination) => void;
  retain: ((retained: boolean) => void) | null;
}) {
  return (
    <FlowRowRetentionContext.Provider value={retain}>
      <FlowRow context={context} onOpenDestination={onOpenDestination} row={item.row} />
    </FlowRowRetentionContext.Provider>
  );
});

// The one place a row's destination is looked up. Each renderer receives an
// already-bound "activate me" or nothing at all, so no renderer knows what its
// kind maps to and none can disagree with `flowRowDestination`.
function FlowRow({
  context,
  onOpenDestination,
  row,
}: {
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
  return <FlowEventFiringRow onOpenDetail={activate} row={row} />;
}
