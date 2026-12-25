import { Cluster, Grid, Inline, Row, Stack, Text } from "@/primitives/StyleUtilities";
import type { InteractionContext } from "./InteractionCards";
import type { DashboardCodeRunRefOutput } from "@/generated/ui/schemas";
import { Fragment, useCallback, useEffect, useId, useState, type ReactNode } from "react";
import { ArrowUp, CaretDown, CaretUp, WarningDiamond } from "@phosphor-icons/react";
import { ChannelFlow, type FlowNote, type FlowUnread } from "./ChannelFlow";
import { FlowDensitySwitch } from "./FlowDensitySwitch";
import { ReplyThreadPanel, type ReplyThreadPanelState } from "./ReplyThreadPanel";
import { replyQuoteFromEvent, type ReplyQuoteView } from "./ReplyQuote";
import { pendingInteractionMessageIds, type ChannelChatEventViewModel } from "./channelChatViewModel";
import { processingAnnouncement, processingIndicatorLabel, type ChannelProcessingState } from "./channelProcessingState";
import {
  FLOW_DENSITY_CONVERSATION_ONLY,
  type ChannelFlowRow,
  type FlowDensity,
  type FlowRowDestination,
} from "./flowRow";
import type { ChannelComposerModel } from "./channelComposerModel";
import { ChannelComposer } from "./ChannelComposer";
import { useChannelComposer } from "./useChannelComposer";
import { useChannelFlowViewport } from "./useChannelFlowViewport";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { tooltip } from "@/primitives/tooltip";
import { SplitSurface } from "@/primitives/SplitSurface";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";

// A stable empty default for `extraFlowRows` — a fresh `[]` literal in the
// destructuring default would be a new array identity every render, which
// would make `flowRows` (below) recompute on every render even when nothing
// changed.
const EMPTY_EXTRA_FLOW_ROWS: readonly ChannelFlowRow[] = [];
const EMPTY_FLOW_NOTES: readonly FlowNote[] = [];

function pendingLabel(events: readonly ChannelChatEventViewModel[], count: number): string {
  const pendingIds = new Set(pendingInteractionMessageIds(events));
  const hasApproval = events.some(event => pendingIds.has(event.messageId) && event.interactionRequest?.intent === "approval");
  const key = hasApproval
    ? count === 1 ? "oneApproval" : "items"
    : count === 1 ? "oneQuestion" : "questions";
  return t(`chat.channelChatSurface.pendingChip.${key}`, { count });
}

export function ChannelChatSurface({
  composer,
  takeStarterPrompt,
  composerIntroduction,
  composerExamples,
  composerRecipient,
  conversationOwner = null,
  density = FLOW_DENSITY_CONVERSATION_ONLY,
  onDensityChange,
  emptyState,
  events,
  extraFlowRows = EMPTY_EXTRA_FLOW_ROWS,
  orderKeyByMessageId,
  flowNotes = EMPTY_FLOW_NOTES,
  heading,
  historyExhausted,
  interactionContext,
  loading,
  loadingOlder = false,
  hideComposer = false,
  onJumpToOriginatingCodeRun,
  onOpenReceivingInference,
  onJumpToWorkItem,
  onJumpToSenderFile,
  onJumpToSenderContext,
  onOpenDestination,
  onOpenReplyThread,
  onMessageLocated,
  onMessageNotFound,
  onMessageSeen,
  onSelectReplyAnchor,
  processingState = "idle",
  processingLabel = null,
  replyAnchor = null,
  resetKey,
  scrollToMessageId,
  onScrollToLatest,
  surfaceError,
  hasOlder = false,
  onLoadOlder,
  thread,
  threadPlacement = "replace",
  unread,
}: {
  composer: ChannelComposerModel;
  composerIntroduction?: ReactNode;
  composerExamples?: ReactNode;
  composerRecipient?: string;
  takeStarterPrompt?: () => string | undefined;
  // The conversation this surface shows, by its owner (connection, Job, and
  // Task or Channel) — the same string `useLiveChannelMessages` names it by.
  // Where the reader was in it is kept under this name while the page lives,
  // so leaving and coming back restores their place (`readingPosition.ts`). A
  // host that leaves it out keeps no reading position: every conversation it
  // shows opens at its foot.
  conversationOwner?: string | null;
  // The content filter's current position.
  // Fully controlled: this surface holds no density state and renders no
  // switch of its own. The Task's own 经过 view (`WorkbenchAgentChannel.tsx`)
  // sources it from `WorkbenchTaskHead`'s switch, over state owned by
  // `WorkbenchWorkspaceProvider` (`useScopeContentFilter`); a caller with no
  // switch to offer (`ChannelsRouteView.tsx`, which builds no `extraFlowRows`
  // for density to filter in the first place) passes a fixed value.
  density?: FlowDensity;
  onDensityChange?: (next: FlowDensity) => void;
  emptyState: ReactNode;
  events: ChannelChatEventViewModel[];
  extraFlowRows?: readonly ChannelFlowRow[];
  orderKeyByMessageId?: ReadonlyMap<string, number>;
  // Notes inside the scrolled conversation that each belong to one Message:
  // every failed Run's card reads directly after the Message whose Run failed,
  // even when newer Messages follow. While its Message is not among the drawn
  // rows (an older page, or no Message is named), a note follows the newest row.
  flowNotes?: readonly FlowNote[];
  // `null` renders no identity band at all — not an empty one. The Task's own
  // 经过 view (`WorkbenchAgentChannel.tsx`) passes `null`: its title, state,
  // lifecycle action, content filter and "详情" toggle are all drawn one
  // level up, by `WorkbenchTaskHead`, so this surface has nothing left to head
  // with. The Channel-scope caller
  // (`ChannelsRouteView.tsx`) still needs this slot for its own rename
  // control, so it stays shared rather than becoming a second, Task-only prop.
  heading: ReactNode | null;
  historyExhausted: boolean;
  interactionContext?: InteractionContext;
  loading: boolean;
  loadingOlder?: boolean;
  hideComposer?: boolean;
  onJumpToOriginatingCodeRun?: (codeRun: DashboardCodeRunRefOutput) => void;
  onOpenReceivingInference?: (contextId: string, inferenceId: string) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  onJumpToSenderFile?: (origin: DashboardCodeRunRefOutput, workdirPath: string) => void;
  onJumpToSenderContext?: (contextId: string) => void;
  // Reaches whatever an activated row names — one item's detail, or the Task
  // the row names. Which of the two it is comes from `flowRowDestination`
  // (flowRow.ts); this surface only carries the callback through. A caller that
  // leaves it out is stating that it can reach neither, and every row there
  // renders as not activatable.
  onOpenDestination?: (destination: FlowRowDestination) => void;
  onOpenReplyThread?: (messageId: string) => void;
  onMessageLocated?: (messageId: string) => void;
  onMessageNotFound?: (messageId: string) => void;
  // A Message the reader has had in view for the dwell (`useSeenMessages`).
  // Being mounted, rendered or scrolled past is not seeing it.
  onMessageSeen?: (messageId: string) => void;
  // The new-messages divider and unread markers the flow draws.
  unread?: FlowUnread;
  // The pending reply parent belongs to the conversation, and a reply history
  // panel the host placed outside this surface binds into the same one.
  onSelectReplyAnchor?: (anchor: ReplyQuoteView | null) => void;
  processingState?: ChannelProcessingState;
  /** The status the header states for the same Agent; the announcement repeats it. */
  processingLabel?: string | null;
  replyAnchor?: ReplyQuoteView | null;
  resetKey: string;
  // One-shot request to scroll a channel message into view and highlight it.
  scrollToMessageId?: string | null;
  onScrollToLatest?: () => void;
  surfaceError?: unknown;
  hasOlder?: boolean;
  onLoadOlder?: () => Promise<void> | void;
  thread?: ReplyThreadPanelState;
  threadPlacement?: "replace" | "sibling";
}) {
  const recipientId = useId();
  const [unreadJump, setUnreadJump] = useState<{ key: string; id: string } | null>(null);
  const unreadJumpId = unreadJump?.key === resetKey ? unreadJump.id : null;
  const unreadBoundary = unread?.boundaryMessageId ?? null;
  const handleMessageLocated = useCallback((messageId: string) => {
    if (messageId === unreadJumpId) setUnreadJump(null);
    else onMessageLocated?.(messageId);
  }, [onMessageLocated, unreadJumpId]);
  const handleMessageNotFound = useCallback((messageId: string) => {
    if (messageId === unreadJumpId) setUnreadJump(null);
    else onMessageNotFound?.(messageId);
  }, [onMessageNotFound, unreadJumpId]);
  const {
    flowContentRef,
    flowRows,
    flowWindow,
    handleViewportBlur,
    handleViewportFocus,
    handleViewportScroll,
    isPinnedToBottom,
    jumpToNextPending,
    olderSentinelRef,
    openGroupIds,
    pendingCount,
    scrollToBottom,
    toggleGroup,
    viewportRef,
  } = useChannelFlowViewport({
    conversationOwner,
    density,
    events,
    extraFlowRows,
    orderKeyByMessageId,
    hasOlder,
    historyExhausted,
    loading,
    loadingOlder,
    onLoadOlder,
    onMessageLocated: handleMessageLocated,
    onMessageNotFound: handleMessageNotFound,
    onMessageSeen,
    resetKey,
    scrollToMessageId: unreadJumpId ?? scrollToMessageId,
    onScrollToLatest,
  });
  const composerController = useChannelComposer({
    composer,
    events,
    onSelectReplyAnchor,
    replyAnchor,
    resetKey,
    scrollToBottom,
    viewportRef,
  });
  const { confirmedMessageId, dispatching, dispatchSend, failedSend, setDraft, composerTextareaRef } = composerController;
  useEffect(() => {
    const textarea = composerTextareaRef.current;
    if (hideComposer || composer.disabled || textarea === null) return;
    const prompt = takeStarterPrompt?.();
    if (prompt === undefined) return;
    setDraft(draft => draft.trim() === "" ? prompt : `${draft}\n\n${prompt}`);
    textarea.focus();
  }, [composer.disabled, hideComposer, takeStarterPrompt, setDraft, composerTextareaRef]);

  // Stable across renders, so a keystroke does not re-render every row the
  // flow holds only to hand them a new copy of the same callback.
  const handleReplyMessage = useCallback(
    (event: ChannelChatEventViewModel) => {
      onSelectReplyAnchor?.(replyQuoteFromEvent(event));
    },
    [onSelectReplyAnchor],
  );

  function handleReplyFromThreadPanel(event: ChannelChatEventViewModel) {
    onSelectReplyAnchor?.(replyQuoteFromEvent(event));
    // This panel replaced the conversation, so binding a parent has to hand the
    // conversation back. A panel placed beside a conversation stays open, and
    // its host does not route Reply through here.
    thread?.onClose();
  }

  const anchoredNotes = new Map<string, ReactNode[]>();
  const trailingNotes: FlowNote[] = [];
  for (const note of flowNotes) {
    if (note.afterMessageId != null && flowWindow.model.indexByMessageId.has(note.afterMessageId)) {
      anchoredNotes.set(note.afterMessageId, [...(anchoredNotes.get(note.afterMessageId) ?? []), <Fragment key={note.key}>{note.content}</Fragment>]);
    } else trailingNotes.push(note);
  }
  const hasPendingRow =
    failedSend !== null || dispatching || confirmedMessageId !== null;
  // Emptiness is a fact about the flow, so it is asked of the rows the flow
  // would draw rather than of the Messages among them. A Task that recorded
  // event firings and spawns and exchanged no Message has a flow to
  // read; asking `events` alone discarded every one of those rows behind the
  // empty state. An in-flight or failed send keeps its status visible even
  // before a canonical Message has arrived.
  const isEmpty = flowRows.length === 0 && !hasPendingRow;
  const showIntroduction = composerIntroduction !== undefined && isEmpty && historyExhausted && !loading;
  const hasActionRail = (hideComposer && pendingCount > 0) || !isPinnedToBottom || unreadBoundary !== null;
  const processingCopy = processingIndicatorLabel(processingState);
  const workingAnnouncement = processingAnnouncement(processingState, processingLabel);
  const pendingAction = pendingCount > 0 ? (
              <Button
                variant="row"
                className="agent-next-pending-button"
                data-pending-count={pendingCount}
                onClick={jumpToNextPending}
                {...tooltip(
                  t("chat.channelChatSurface.jumpToNextPending", { count: pendingCount }),
                  "top",
                )}
              >
                <WarningDiamond size={15} weight="bold" />
                <span className="agent-next-pending-label">{pendingLabel(events, pendingCount)}</span>
                <ArrowUp size={14} weight="bold" aria-hidden="true" />
              </Button>
            ) : null;

  return (
    <Row gap="loose" className="agent-chat-surface" data-first-use={showIntroduction} data-empty={isEmpty}>
      {heading !== null ? (
        <Cluster gap="normal" className="agent-chat-head is-identity">
          <Grid columns="implicit" gap="tight" className="agent-chat-heading">{heading}</Grid>
        </Cluster>
      ) : null}
      <SplitSurface
        className="agent-chat-body"
        layout="conversation"
        detailOpen={thread !== undefined && threadPlacement === "sibling"}
        data-reply-layout={thread === undefined ? "closed" : threadPlacement}
      >
        <Stack gap="0"
          className="agent-thread-viewport"
          onBlur={handleViewportBlur}
          onFocus={handleViewportFocus}
          onScroll={handleViewportScroll}
          ref={viewportRef}
        >
          {/* Everything the viewport scrolls over, in one box, so that its
              height is a thing that can be observed. It adds no spacing, skin
              or scrolling of its own: it stacks its children exactly as the
              viewport did directly (`.agent-thread-content`, chat.css). */}
          <Stack gap="0" className="agent-thread-content" ref={flowContentRef}>
          {loading && isEmpty ? (
            <LoadingIndicator
              className="ch-loading-pane ch-loading-pane--thread"
              label={t("chat.channelChatSurface.loadingMessages")}
              layout="block"
              size="lg"
            />
          ) : isEmpty ? (
            <>
              {onDensityChange !== undefined && !showIntroduction ? (
                <Cluster wrap="nowrap" gap="normal" className="flow-density-control">
                  <FlowDensitySwitch density={density} onDensityChange={onDensityChange} />
                </Cluster>
              ) : null}
              {emptyState}
            </>
          ) : (
            <>
              {hasOlder ? (
                <Row justify="center"
                  aria-hidden="true"
                  className="agent-thread-older-sentinel"
                  ref={olderSentinelRef}
                >
                  {loadingOlder ? (
                    <LoadingIndicator label={t("chat.channelChatSurface.loadingMessages")} />
                  ) : null}
                </Row>
              ) : null}
              {/* The density notifier rides on the same mount the rows do.
                  With no rows there is nothing to draw at either density, so
                  a Task whose flow is empty reports no density and its CodeRun
                  list stays unfetched — which is the outcome
                  `impl/console-code-run-fetch` wanted anyway. */}
              {flowRows.length > 0 ? (
                <ChannelFlow
                  rows={flowRows}
                  interactionContext={interactionContext}
                  density={density}
                  onDensityChange={onDensityChange}
                  hideOwnDensitySwitch={onDensityChange === undefined}
                  openGroupIds={openGroupIds}
                  onToggleGroup={toggleGroup}
                  onJumpToOriginatingCodeRun={onJumpToOriginatingCodeRun}
                  onOpenReceivingInference={onOpenReceivingInference}
                  onJumpToWorkItem={onJumpToWorkItem}
                  onJumpToSenderFile={onJumpToSenderFile}
                  onJumpToSenderContext={onJumpToSenderContext}
                  onOpenDestination={onOpenDestination}
                  onOpenReplyThread={onOpenReplyThread}
                  onReplyMessage={handleReplyMessage}
                  canReply={!hideComposer && composer.target !== null && !composer.disabled}
                  processingState="idle"
                  unread={unread}
                  window={flowWindow}
                  afterMessages={anchoredNotes}
                />
              ) : null}
              {loading ? (
                <Grid columns="single" gap="tight" className="chat-thread-list">
                  <LoadingIndicator label={t("chat.channelChatSurface.loadingMessages")} />
                </Grid>
              ) : null}
            </>
          )}
          {trailingNotes.map((note) => <Fragment key={note.key}>{note.content}</Fragment>)}
          </Stack>
        </Stack>
        {thread !== undefined ? (
          <ReplyThreadPanel
            interactionContext={interactionContext}
            onJumpToOriginatingCodeRun={onJumpToOriginatingCodeRun}
            onOpenReceivingInference={onOpenReceivingInference}
            onJumpToWorkItem={onJumpToWorkItem}
            onJumpToSenderFile={onJumpToSenderFile}
            onJumpToSenderContext={onJumpToSenderContext}
            onOpenReplyThread={onOpenReplyThread}
            onReplyMessage={handleReplyFromThreadPanel}
            onSubmitReply={async (message) => {
              const target = composer.target;
              const rootEvent = thread.events[0];
              if (target === null || rootEvent === undefined) {
                return;
              }
              await composer.onSend({
                attachments: [],
                message,
                replyAnchor: replyQuoteFromEvent(rootEvent),
                target,
              });
            }}
            canReply={!hideComposer && composer.target !== null && !composer.disabled}
            state={thread}
          />
        ) : null}
        {hasActionRail ? (
          <Grid align="center" columns="implicit" className="agent-chat-action-rail">
            {hideComposer ? pendingAction : null}
            {unreadBoundary === null ? null : (
              <Button
                aria-label={t("chat.flow.jumpToUnread")}
                variant="row"
                className="agent-scroll-bottom-button agent-jump-unread-button"
                onClick={() => setUnreadJump({ key: resetKey, id: unreadBoundary })}
              >
                <CaretUp aria-hidden="true" size={16} weight="bold" />
              </Button>
            )}
            {!isPinnedToBottom ? (
              <Button
                aria-label={t("chat.channelChatSurface.scrollToLatest")}
                variant="row"
                className="agent-scroll-bottom-button"
                onClick={scrollToBottom}
              >
                <CaretDown size={16} weight="bold" />
              </Button>
            ) : null}
          </Grid>
        ) : null}
      </SplitSurface>
      {!hideComposer ? <div className="chat-composer-status">
        {!dispatching && confirmedMessageId === null && failedSend === null ? pendingAction : null}
        {dispatching || confirmedMessageId !== null ? <Row as="p" align="center" gap="normal" className="perdura-text-metadata chat-send-status" role="status">{t(dispatching ? "chat.channelChatSurface.dispatchingStatus" : "chat.channelChatSurface.confirmedStatus")}</Row> : failedSend !== null || pendingCount > 0 ? null : processingCopy === null ? null : <Inline align="center" gap="normal" className={`perdura-text-metadata perdura-text-semibold ${`agent-processing-indicator is-${processingState}`}`} role="status"><span>{processingCopy}</span></Inline>}
        {workingAnnouncement === null ? null : <p className="sr-only" role="status">{workingAnnouncement}</p>}
              {failedSend !== null ? <Row align="center" gap="normal" className="perdura-text-metadata chat-send-status" role="status">
                <span>{t("chat.channelChatSurface.unknownSendStatus")}</span>
                <Button variant="ghost" disabled={dispatching} onClick={() => { void dispatchSend(failedSend).catch(() => undefined); }}>{t("personal.retry")}</Button>
              </Row> : null}
      </div> : null}
      <FailureNote className="agent-composer-error" failure={surfaceError} />
      {showIntroduction ? composerIntroduction : null}
      {!hideComposer && composerRecipient !== undefined ? <Text as="p" role="metadata" id={recipientId} className="channel-composer-recipient sr-only">{t("personal.messageRecipient", { recipient: composerRecipient })}</Text> : null}
      <ChannelComposer
        composer={composer}
        controller={composerController}
        hideComposer={hideComposer}
        labelledBy={composerRecipient === undefined ? undefined : recipientId}
        onSelectReplyAnchor={onSelectReplyAnchor}
        replyAnchor={replyAnchor}
      />
      {showIntroduction ? composerExamples : null}
    </Row>
  );
}
