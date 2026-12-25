import { Cluster, Grid, Inline, Row, Stack } from "@/primitives/StyleUtilities";
import type { InteractionContext } from "./InteractionCards";
import type { DashboardCodeRunRefOutput } from "@/generated/ui/schemas";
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
import { ExecutionGroupHead, executionGroupStatus } from "./ExecutionGroup";
import { FlowCodeRunRow } from "./FlowCodeRunRow";
import { FlowDensitySwitch } from "./FlowDensitySwitch";
import { FlowEventFiringRow } from "./FlowEventFiringRow";
import {
  filterFlowRowsByDensity,
  flowRowDestination,
  flowRowId,
  FLOW_DENSITY_CONVERSATION_ONLY,
  type ChannelFlowCodeRunRow,
  type ChannelFlowRow,
  type FlowDensity,
  type FlowRowDestination,
} from "./flowRow";
import { FlowRowRetentionContext } from "./flowRowRetention";
import { FlowSpawnRow } from "./FlowSpawnRow";
import { formatMeasuredWallTime } from "@/domains/workbench/format";
import { t } from "@/infra/i18n/t";

const NO_OPEN_GROUPS: ReadonlySet<string> = new Set();

function isFailedFlowCodeRun(row: ChannelFlowCodeRunRow): boolean {
  return !row.folded && row.status === "failed";
}

function isRunningFlowCodeRun(row: ChannelFlowCodeRunRow): boolean {
  return !row.folded && (row.status === "queued" || row.status === "running");
}

function isInterruptedFlowCodeRun(row: ChannelFlowCodeRunRow): boolean {
  return !row.folded && row.status === "interrupted";
}

/**
 * One row of the flow's window (LCR-EVERY-ROW-KIND-IS-ONE-ITEM): a Message, an
 * interaction request or reply, a spawn, an event firing, a single CodeRun or a
 * folded run of CodeRuns (`row`); the header of a run of CodeRuns (`group_head`);
 * and, while that run is open, each of its CodeRuns (`group_code_run`).
 */
export type FlowItem =
  | { kind: "row"; key: string; row: ChannelFlowRow }
  | {
      kind: "group_head";
      key: string;
      open: boolean;
      rows: readonly ChannelFlowCodeRunRow[];
    }
  | {
      kind: "group_code_run";
      key: string;
      connectsToNextRow: boolean;
      row: ChannelFlowCodeRunRow;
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
 * The one derivation of the flow's items: the density filter and CodeRun
 * grouping decide which rows exist, and the open runs decide which of their
 * CodeRuns are rows of their own. A response folded into an earlier one draws
 * nothing, so it is no item.
 */
export function buildFlowModel(
  rows: readonly ChannelFlowRow[],
  density: FlowDensity,
  openGroupIds: ReadonlySet<string> = NO_OPEN_GROUPS,
): FlowModel {
  const messageEvents = rows.flatMap((row) =>
    row.kind === "message" || row.kind === "interaction" || row.kind === "interaction_reply"
      ? [row.event]
      : [],
  );
  const { requests, responsesByRequest, approvalChecklists } = buildThreadRowIndex(messageEvents);
  const items: FlowItem[] = [];
  for (const group of groupAdjacentCodeRunRows(filterFlowRowsByDensity(rows, density))) {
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
          kind: "group_code_run",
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

export const ChannelFlow = memo(function ChannelFlow({
  rows,
  interactionContext,
  density: controlledDensity,
  onDensityChange,
  hideOwnDensitySwitch,
  onJumpToOriginatingCodeRun,
  onOpenReceivingInference,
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
  density?: FlowDensity;
  onDensityChange?: (next: FlowDensity) => void;
  hideOwnDensitySwitch: boolean;
  onJumpToOriginatingCodeRun?: (codeRun: DashboardCodeRunRefOutput) => void;
  onOpenReceivingInference?: (contextId: string, inferenceId: string) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  onJumpToSenderFile?: (origin: DashboardCodeRunRefOutput, workdirPath: string) => void;
  onJumpToSenderContext?: (contextId: string) => void;
  onOpenReplyThread?: (messageId: string) => void;
  onReplyMessage?: (event: ChannelChatEventViewModel) => void;
  onOpenDestination?: (destination: FlowRowDestination) => void;
  onToggleGroup?: (groupId: string) => void;
  openGroupIds?: ReadonlySet<string>;
  canReply?: boolean;
  processingState?: ChannelProcessingState;
  unread?: FlowUnread;
  window?: FlowWindow;
  afterMessages?: ReadonlyMap<string, readonly ReactNode[]>;
}) {
  const [internalDensity, setInternalDensity] = useState<FlowDensity>(
    FLOW_DENSITY_CONVERSATION_ONLY,
  );
  const [internalOpenGroupIds, setInternalOpenGroupIds] = useState<ReadonlySet<string>>(
    NO_OPEN_GROUPS,
  );
  const density = controlledDensity ?? internalDensity;
  const openGroupIds = controlledOpenGroupIds ?? internalOpenGroupIds;
  const handleDensityChange = onDensityChange ?? setInternalDensity;
  const handleToggleGroup = useCallback(
    (groupId: string) => {
      if (controlledToggleGroup !== undefined) {
        controlledToggleGroup(groupId);
        return;
      }
      setInternalOpenGroupIds((current) => toggledGroupIds(current, groupId));
    },
    [controlledToggleGroup],
  );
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
            <FlowDensitySwitch density={density} onDensityChange={handleDensityChange} />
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
                onToggleGroup={handleToggleGroup}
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
                  onToggleGroup={handleToggleGroup}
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
    && item.kind === "row"
    && (item.row.kind === "message" || item.row.kind === "interaction") && item.row.event.kind !== "user";
}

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
  const kindClass =
    item.kind === "group_head"
      ? ` chat-flow-item--group-head${item.open ? " is-open" : ""}`
      : item.kind === "group_code_run"
        ? ` chat-flow-item--group-step${item.connectsToNextRow ? "" : " is-run-last"}`
        : "";
  const className = `chat-flow-item${kindClass}${isLast ? " is-flow-last" : ""}${unread ? " is-unread" : ""}`;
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
        <ExecutionGroupHead
          className="flow-step-cluster"
          count={item.rows.length}
          metaText={codeRunClusterMetaText(item.rows)}
          onToggle={() => onToggleGroup(item.key)}
          open={item.open}
          status={codeRunClusterStatus(item.rows)}
        />
      ) : item.kind === "group_code_run" ? (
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
  | { kind: "code_run_cluster"; id: string; rows: ChannelFlowCodeRunRow[] };

function groupAdjacentCodeRunRows(rows: readonly ChannelFlowRow[]): GroupedFlowRow[] {
  const groups: GroupedFlowRow[] = [];
  let codeRunGroup: ChannelFlowCodeRunRow[] = [];
  const flush = () => {
    if (codeRunGroup.length === 1) {
      groups.push({ kind: "row", row: codeRunGroup[0]! });
    } else if (codeRunGroup.length > 1) {
      groups.push({
        kind: "code_run_cluster",
        id: `code-run-cluster:${flowRowId(codeRunGroup[0]!)}`,
        rows: codeRunGroup,
      });
    }
    codeRunGroup = [];
  };
  for (const row of rows) {
    if (row.kind === "code_run") {
      codeRunGroup.push(row);
      continue;
    }
    flush();
    groups.push({ kind: "row", row });
  }
  flush();
  return groups;
}

function codeRunClusterStatus(rows: readonly ChannelFlowCodeRunRow[]) {
  return executionGroupStatus({
    anyFailed: rows.some(isFailedFlowCodeRun),
    anyRunning: rows.some(isRunningFlowCodeRun),
    anyInterrupted: rows.some(isInterruptedFlowCodeRun),
  });
}

// Header meta uses server-computed `groupDurationMs` when present and never
// sums durations in the browser.
function codeRunClusterMetaText(rows: readonly ChannelFlowCodeRunRow[]): string {
  const firstRow = rows[0];
  const time = firstRow === undefined ? "" : firstRow.sentAtLabel;
  const durationMs = rows.find((row) => row.groupDurationMs != null)?.groupDurationMs ?? null;
  if (durationMs === null) {
    return time;
  }
  return t("chat.flow.codeRun.groupMeta", {
    duration: formatMeasuredWallTime(durationMs),
    time,
  });
}

function FlowRow({
  connectsToNextRow = false,
  context,
  onOpenDestination,
  row,
}: {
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
  return <FlowCodeRunRow connectsToNextRow={connectsToNextRow} onOpenDetail={activate} row={row} />;
}
