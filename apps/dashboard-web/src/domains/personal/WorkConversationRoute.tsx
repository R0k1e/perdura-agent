import { Cluster, Row, Stack, Text } from "@/primitives/StyleUtilities";
import { useConnectionBackendSectionQuery } from "@/infra/query/backendSectionQuery";
import { useHeldRead } from "@/infra/query/heldRead";
import { ArrowLeft, ChatCircle, ClockCounterClockwise } from "@phosphor-icons/react";
import { Activity, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import type { WorkspaceUrlSnapshot } from "@/app/workspaceUrlState";
import { messageDashboardSnapshot } from "@/domains/chat/messageDashboardLinks";
import { useConnectionApi } from "@/app/useConnectionApi";
import { dashboardCancelPersonalDelegation, getDashboardChannelsEventsUrl, uploadUiApiV1ContextsContextIdUploadPost } from "@/generated/ui/client";
import type { DashboardCodeRunRefOutput, DashboardPersonalDelegationViewOutput } from "@/generated/ui/schemas";
import { sendChannelMessage } from "@/domains/channels/channelCommands";
import { conversationSendKey } from "./useHeaderAgentStatus";
import { MessageReferenceContext } from "@/domains/chat/MessageReferenceCards";
import { ChannelChatSurface } from "@/domains/chat/ChannelChatSurface";
import type { FlowNote } from "@/domains/chat/ChannelFlow";
import {
  codeRunActivityToFlowRow,
  FLOW_DENSITY_CONVERSATION_ONLY,
  FLOW_DENSITY_FULL_ACTIVITY,
  type ChannelFlowCodeRunDetailRow,
  type FlowDensity,
  type FlowRowDestination,
} from "@/domains/chat/flowRow";
import type { ChannelSendSnapshot } from "@/domains/chat/channelComposerModel";
import { parseSerializedChannelMessage, type ChannelChatEventViewModel } from "@/domains/chat/channelChatViewModel";
import { useChannelChatEvents, useLiveChannelMessages } from "@/domains/chat/useLiveChannelMessages";
import { useAcknowledgeChannelRead } from "@/domains/chat/useAcknowledgeChannelRead";
import { useChannelActivityQuery, useChannelMessagesQuery, useChannelReplyThreadQuery, useContextChannelsQuery } from "@/domains/channels/channelQueries";
import { flattenChannelActivityPages, flattenChannelMessagePages } from "@/infra/channelMessagePagination";
import { openManagedEventSource } from "@/infra/eventSourceLifecycle";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";
import { requireApiClient } from "@/infra/platform/apiClient";
import { takesMessages } from "@/infra/platform/agentOpenness";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { tooltip } from "@/primitives/tooltip";
import { Button } from "@/primitives/Button";
import { filterChannels } from "@/domains/channels/channelSearch";
import { orderChannelsForRail } from "@/domains/channels/channelRailOrder";
import { TextField } from "@/primitives/TextField";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { useContextDetailQuery, useContextProgressQuery, useContextRunQuery, usePersonalContextQuery, usePersonalDelegationsQuery } from "./contextQueries";
import { receiverExecution } from "./contextExecutionState";
import { ConversationRunFailure } from "./runFailure";
import { agentStatus } from "./agentStatus";
import { presentedAgentStatus } from "./AgentStatusLine";
import { processingStateOf } from "@/domains/chat/channelProcessingState";
import { type ReplyQuoteView } from "@/domains/chat/ReplyQuote";
import { AgentPanelAction, useInlineAgentPresentation } from "./agentPresentation";
import { SourceUnavailable, RetryableFailure } from "./ContextQueryView";
import { ContextUnavailableCause } from "./ContextUnavailableCause";

import { FirstUseExamples, FirstUseIntroduction } from "./PersonalHome";

export function WorkConversationRoute({ target, focus, onNavigate, onOpenDashboard, opening, takeStarterPrompt }: {
  opening?: number;
  // Opens a Dashboard place a message links.
  onOpenDashboard?: (snapshot: WorkspaceUrlSnapshot) => void;
  takeStarterPrompt?: () => string | undefined;
  target: ContextTarget;
  focus: ContextFocus | null;
  onNavigate: (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;
}) {
  const { api } = useConnectionApi(target.connectionId);
  const inline = useInlineAgentPresentation();
  const queryClient = useQueryClient();
  const context = useContextDetailQuery(api, target);
  const personal = usePersonalContextQuery(api, target.connectionId);
  const sendIntents = useRef(new WeakMap<ChannelSendSnapshot, { idempotencyKey: string }>());
  const uploadedAttachments = useRef(new WeakMap<ChannelSendSnapshot, Map<string, { name: string; resource_id: string }>>());
  const channels = useContextChannelsQuery(api, target.connectionId, target.contextId);
  const progress = useContextProgressQuery(api, target);
  const heldChannels = useHeldRead(channels), heldProgress = useHeldRead(progress);
  const progressExecution = receiverExecution(progress.data?.inferences ?? [], target.inferenceId);
  const historicalExecution = useContextRunQuery(api, progress.isSuccess && target.inferenceId !== null && progressExecution === null ? target : null);
  const execution = progressExecution ?? historicalExecution.data?.inference;
  const presented = presentedAgentStatus(progress.data, context.data);
  const status = agentStatus({ available: progress.isSuccess, pendingDecisions: progress.data?.pending_requests.length ?? 0, runs: progress.data?.inferences ?? [], needsAttention: progress.data?.attention_inference_id != null });
  const explicitChannel = focus?.kind === "channel" || focus?.kind === "message" || focus?.kind === "thread" ? focus.channelId : null;
  const channel = channels.data?.find((item) => item.channel_id === explicitChannel) ?? (explicitChannel === null ? channels.data?.find((item) => item.is_default) : undefined);
  const channelId = channel?.channel_id ?? null;
  const [density, setDensity] = useState<FlowDensity>(FLOW_DENSITY_CONVERSATION_ONLY);
  const fullActivity = density === FLOW_DENSITY_FULL_ACTIVITY;
  const messages = useChannelMessagesQuery(api, target.connectionId, target.contextId, channelId);
  const activity = useChannelActivityQuery(api, target.connectionId, target.contextId, channelId, { enabled: fullActivity });
  const anchor = focus?.kind === "thread" ? focus.messageId : null;
  const thread = useChannelReplyThreadQuery(api, target.connectionId, target.contextId, channelId, anchor);
  const owner = channelId === null ? null : JSON.stringify([target.connectionId, target.contextId, channelId]);
  const servedMessages = useMemo(() => flattenChannelMessagePages(messages.data?.pages), [messages.data]);
  const flattenedActivity = useMemo(
    () => (fullActivity && activity.data !== undefined ? flattenChannelActivityPages(activity.data.pages) : null),
    [fullActivity, activity.data],
  );
  const served = flattenedActivity?.servedMessages ?? servedMessages;
  const extraFlowRows = useMemo(
    () =>
      flattenedActivity === null
        ? ([] as readonly ChannelFlowCodeRunDetailRow[])
        : flattenedActivity.codeRunItems
            .map(codeRunActivityToFlowRow)
            .filter((row): row is ChannelFlowCodeRunDetailRow => row !== null),
    [flattenedActivity],
  );
  const orderKeyByMessageId = flattenedActivity?.orderKeyByMessageId;
  const activeFeed = fullActivity ? activity : messages;
  const live = useLiveChannelMessages(served, owner);
  const personalId = personal.data?.context_id;
  const personalTitle = personal.data?.title ?? undefined;
  const eventOptions = useMemo(() => api === null ? null : { apiRootUrl: api.rootUrl(), target, personalContextId: personalId, personalTitle }, [api, target, personalId, personalTitle]);
  const events = useChannelChatEvents(live.messages, eventOptions);
  const requestIds = useMemo(() => personalId === target.contextId
    ? [...new Set(events.filter(event => event.senderIsOperator === true).map(event => event.messageId))]
    : [], [events, personalId, target.contextId]);
  const delegations = usePersonalDelegationsQuery(api, target.connectionId, requestIds);
  const cancelDelegation = useMutation({
    mutationFn: (intent: MutationIntent<DashboardPersonalDelegationViewOutput>) =>
      dashboardCancelPersonalDelegation(intent.workspace_id, intent.work_item_id,
        { request_message_id: intent.request_message_id }, mutationRequestOptions(intent),
        requireApiClient(api, "cancelPersonalDelegation").fetch),
    onSettled: (_result, _error, intent) => Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.personalDelegations(target.connectionId, requestIds) }),
      queryClient.invalidateQueries({ queryKey: queryKeys.contextScope(target.connectionId, intent.workspace_id) }),
    ]),
  });
  const threadMessages = useMemo(() => thread.data === undefined ? [] : [thread.data.pages[0].root, ...thread.data.pages.flatMap((page) => page.replies)], [thread.data]);
  const threadEvents = useChannelChatEvents(threadMessages, eventOptions);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historySearch, setHistorySearch] = useState("");
  const [historyMessage, setHistoryMessage] = useState<string | null>(null);
  const [channelSearch, setChannelSearch] = useState("");
  const [reply, setReply] = useState<ReplyQuoteView | null>(null);
  const previousOwner = useRef(owner);
  useEffect(() => {
    if (previousOwner.current === owner) return;
    previousOwner.current = owner;
    setReply(null); setHistorySearch(""); setHistoryMessage(null); setHistoryOpen(false); setDensity(FLOW_DENSITY_CONVERSATION_ONLY);
  }, [owner]);
  // Keep the initial divider available even after the read cursor advances.
  const arrivalKey = owner === null ? null : JSON.stringify([owner, opening]);
  const arrival = useRef<{ key: string; boundary: string | null; count: number } | null>(null);
  if (arrivalKey !== null && channel !== undefined && arrival.current?.key !== arrivalKey) {
    arrival.current = { key: arrivalKey, boundary: channel.first_unread_message_id ?? null, count: channel.unread_count ?? 0 };
  }
  const initialUnread = arrivalKey !== null && arrival.current?.key === arrivalKey ? arrival.current : null;
  const [landedArrival, setLandedArrival] = useState<string | null>(null);
  const messageFocus = focus?.kind === "message" ? focus : null;
  const latestDelivery = messageFocus?.preferLatest === true && live.messages.at(-1)?.message_id === messageFocus.messageId;
  const requestsLatest = latestDelivery || (focus?.kind === "channel" && focus.preferLatest === true);
  const requestsFirstUnread = focus?.kind === "channel" && focus.firstUnread === true;
  const unreadFocus = requestsFirstUnread && landedArrival !== arrivalKey ? initialUnread?.boundary : null;
  const openAtLatest = !requestsFirstUnread && (requestsLatest || (messageFocus === null && historyMessage === null && initialUnread?.boundary != null && landedArrival !== arrivalKey));
  const firstUnread = channel?.first_unread_message_id ?? null;
  const unread = useMemo(() => ({
    boundaryMessageId: initialUnread?.boundary ?? null,
    count: initialUnread?.count ?? 0,
    firstUnreadMessageId: firstUnread,
  }), [initialUnread, firstUnread]);
  const acknowledge = useAcknowledgeChannelRead({ api, connectionId: target.connectionId, contextId: target.contextId, channelId });
  const messageOrder = useMemo(() => new Map(live.messages.map((message, index) => [message.message_id, index])), [live.messages]);
  const acknowledged = useRef<{ owner: string | null; index: number }>({ owner: null, index: -1 });
  // A seen Message advances the read cursor only when it is at or after the first
  // unread one and beyond what this surface already acknowledged.
  const seen = useCallback((messageId: string) => {
    const index = messageOrder.get(messageId);
    if (firstUnread === null || index === undefined || index < (messageOrder.get(firstUnread) ?? 0)) return;
    if (acknowledged.current.owner === owner && acknowledged.current.index >= index) return;
    acknowledged.current = { owner, index };
    void acknowledge(messageId);
  }, [acknowledge, firstUnread, messageOrder, owner]);
  const streamCursor = messages.data?.pages[0]?.stream_cursor;
  const streamCheckpoint = useRef<{ owner: string; cursor: string } | null>(null);
  if (owner !== null && streamCursor !== undefined && streamCheckpoint.current?.owner !== owner) streamCheckpoint.current = { owner, cursor: streamCursor };
  const streamReady = owner !== null && streamCheckpoint.current?.owner === owner;
  const threadAnchor = useRef(anchor);
  threadAnchor.current = anchor;
  useEffect(() => {
    if (api === null || channelId === null || owner === null || !streamReady || streamCheckpoint.current === null) return;
    const stream = openManagedEventSource({
      api,
      url: api.url(getDashboardChannelsEventsUrl(target.contextId, channelId, { after_cursor: streamCheckpoint.current.cursor })),
      eventNames: ["message", "message_updated"],
      reconnectOnError: true,
      onOpen: () => {
        void queryClient.invalidateQueries({ queryKey: queryKeys.channelMessages(target.connectionId, target.contextId, channelId) });
        void queryClient.invalidateQueries({ queryKey: queryKeys.channelActivity(target.connectionId, target.contextId, channelId) });
      },
      onMessage: (event) => {
        const message = parseSerializedChannelMessage(event.data);
        if (message === null || message.channel !== channelId) return false;
        if (event.lastEventId !== "") streamCheckpoint.current = { owner, cursor: event.lastEventId };
        live.receive(owner, message);
        void queryClient.invalidateQueries({ queryKey: queryKeys.contextChannels(target.connectionId, target.contextId) });
        if (threadAnchor.current !== null) void queryClient.invalidateQueries({ queryKey: queryKeys.channelReplyThread(target.connectionId, target.contextId, channelId, threadAnchor.current) });
        return false;
      },
    });
    return stream.close;
  }, [api, target.connectionId, target.contextId, channelId, owner, streamReady, live.receive, queryClient]);
  const send = useMutation({ mutationKey: conversationSendKey(target.connectionId, target.contextId), mutationFn: async (snapshot: ChannelSendSnapshot) => {
    if (api === null) throw new Error("A connection is required to send a message");
    const intent = sendIntents.current.get(snapshot) ?? createMutationIntent(snapshot.target);
    sendIntents.current.set(snapshot, intent);
    const retained = uploadedAttachments.current.get(snapshot) ?? new Map<string, { name: string; resource_id: string }>();
    uploadedAttachments.current.set(snapshot, retained);
    const attachments = await Promise.all(snapshot.attachments.map(async (attachment) => {
      const existing = retained.get(attachment.id);
      if (existing !== undefined) return existing;
      const uploaded = await uploadUiApiV1ContextsContextIdUploadPost(snapshot.target.contextId, { file: attachment.file }, mutationRequestOptions(createMutationIntent({ attachmentId: attachment.id })), api.fetch);
      const reference = { name: uploaded.filename, resource_id: uploaded.resource_id };
      retained.set(attachment.id, reference);
      return reference;
    }));
    const receipt = await sendChannelMessage(api, snapshot.target, { message: snapshot.message, attachments, reply_to_message_id: snapshot.replyAnchor?.messageId ?? null }, intent);
    void queryClient.invalidateQueries({ queryKey: queryKeys.channelMessages(snapshot.target.connectionId, snapshot.target.contextId, snapshot.target.channelId) });
    void queryClient.invalidateQueries({ queryKey: queryKeys.channelActivity(snapshot.target.connectionId, snapshot.target.contextId, snapshot.target.channelId) });
    void queryClient.invalidateQueries({ queryKey: queryKeys.contextChannels(snapshot.target.connectionId, snapshot.target.contextId) });
    return receipt;
  } });
  const backend = useConnectionBackendSectionQuery(api, target.connectionId);
  if (api === null) return <SourceUnavailable />;
  if (heldChannels.isPending) return <LoadingIndicator />;
  if (heldChannels.isError) return <RetryableFailure connectionId={target.connectionId} failure={heldChannels.error} onRetry={() => { void channels.refetch(); }} />;
  if (channels.data === undefined) return <LoadingIndicator />;
  if (channel === undefined) return <SurfaceEmptyState icon={<ChatCircle aria-hidden="true" size={24} />} title={explicitChannel === null ? t("channels.rail.empty") : t("personal.channelUnavailable")} body={explicitChannel === null ? t("channels.rail.emptyBody") : undefined} />;
  const invite = inline && progress.isSuccess && progress.data.inferences.length === 0;
  // The failed Run the runtime still retries: the Context's latest work, shown while nothing newer runs.
  const retryableRunId = status === "problem" ? progress.data?.attention_inference_id ?? null : null;
  const flowNotes: FlowNote[] = failedRunIds(events, retryableRunId).map((inferenceId) => ({
    key: inferenceId,
    afterMessageId: runMessageId(events, inferenceId),
    content: <ConversationRunFailure api={api} target={target} inferenceId={inferenceId} run={progress.data?.inferences.find((run) => run.inference_id === inferenceId && run.phase === "failed")} retryable={inferenceId === retryableRunId} folder={context.data?.workspace_folder?.path ?? null} onNavigate={onNavigate} />,
  }));
  for (const item of delegations.data ?? []) {
    const workspace = { connectionId: target.connectionId, contextId: item.workspace_id, inferenceId: null };
    flowNotes.push({
      key: JSON.stringify([item.workspace_id, item.work_item_id]),
      afterMessageId: item.request_message_id,
      content: <Stack gap="tight">
        <Cluster gap="tight">
          {item.phase === null ? null : <Text role="metadata">{t(`personal.delegation.phase.${item.phase}`)}</Text>}
          <Button variant="secondary" size="sm" onClick={() => onNavigate(workspace, "progress", { kind: "work_item", workItemId: item.work_item_id })}>{item.goal}</Button>
          {item.unavailable !== null && item.unavailable !== undefined ? null : item.phase === "completed" || item.phase === "cancelled" ?
            <Button variant="secondary" size="sm" onClick={() => onNavigate(workspace, "progress", { kind: "receipt", workItemId: item.work_item_id })}>{t("personal.delegation.receipt")}</Button> :
            <Button variant="secondary" size="sm" disabled={cancelDelegation.isPending} onClick={() => cancelDelegation.mutate(createMutationIntent(item))}>{t("personal.delegation.cancel")}</Button>}
        </Cluster>
        {item.unavailable === null || item.unavailable === undefined ? null : item.unavailable.cause === null ?
          <p className="context-unavailable-cause">{t("personal.delegation.unavailable")}</p> :
          <ContextUnavailableCause connectionId={target.connectionId} contextId={item.workspace_id} owner={{ contextId: item.unavailable.context_id, cause: item.unavailable.cause, failure: item.unavailable.failure, plugins: item.unavailable.plugins }} />}
        {cancelDelegation.isError && cancelDelegation.variables?.workspace_id === item.workspace_id && cancelDelegation.variables.work_item_id === item.work_item_id ?
          <RetryableFailure connectionId={target.connectionId} failure={cancelDelegation.error} onRetry={() => { if (cancelDelegation.variables !== undefined) cancelDelegation.mutate(cancelDelegation.variables); }} /> : null}
      </Stack>,
    });
  }
  const jumpCodeRun = (codeRun: DashboardCodeRunRefOutput) => onNavigate({ connectionId: target.connectionId, contextId: codeRun.context_id, inferenceId: codeRun.inference_id }, "records", { kind: "code_run", codeRunId: codeRun.code_run_id });
  const openFlowDestination = (destination: FlowRowDestination) => {
    if (destination.kind === "context") {
      onNavigate({ connectionId: target.connectionId, contextId: destination.contextId, inferenceId: null }, "progress");
      return;
    }
    if (destination.focus.kind === "code_run" && destination.codeRun !== undefined) {
      jumpCodeRun(destination.codeRun);
      return;
    }
    onNavigate(target, "records", destination.focus);
  };
  return <Stack gap="0" className="personal-conversation" data-run-phase={execution?.phase}>
    {channels.data.length > 1 ? <AgentPanelAction><Button variant="icon" {...tooltip(t("personal.conversationHistory"))} aria-pressed={historyOpen} onClick={() => setHistoryOpen((value) => !value)}><ClockCounterClockwise aria-hidden="true" size={16} /></Button></AgentPanelAction> : null}
    <Activity mode={historyOpen ? "hidden" : "visible"}><Stack gap="0" className="personal-conversation-chat">
    {channels.data.length > 1 ? <TextField value={channelSearch} onChange={setChannelSearch} label={t("personal.searchChannels")} /> : null}
    {channels.data.length > 1 ? <Row as="nav" gap="tight" className="personal-conversation-channels" aria-label={t("personal.views.conversation")}>{orderChannelsForRail(filterChannels(channels.data, channelSearch)).map((item) => <Button key={item.channel_id} variant="tab" aria-current={item.channel_id === channelId ? "page" : undefined} onClick={() => onNavigate(target, "conversation", { kind: "channel", channelId: item.channel_id })}>{item.name || t("personal.views.conversation")}{item.unread_count > 0 ? ` (${item.unread_count})` : ""}</Button>)}</Row> : null}
    {heldProgress.isError ? <RetryableFailure connectionId={target.connectionId} failure={heldProgress.error} onRetry={() => { void progress.refetch(); }} /> : null}
    <MessageReferenceContext.Provider value={{ connectionId: target.connectionId, api, localFiles: backend.data?.access.can_manage_devices === true, openFile: (origin, path, root = "workspace") => onNavigate({ connectionId: target.connectionId, contextId: origin.context_id, inferenceId: origin.inference_id }, "files", { kind: "file", root, path }), openDashboardLink: onOpenDashboard === undefined ? undefined : (link) => onOpenDashboard(messageDashboardSnapshot(link, target.connectionId)) }}>
    <ChannelChatSurface
      composerRecipient={context.data?.title ?? t(personalId === target.contextId ? "personal.personalAgent" : "personal.unknownWorkSource")}
      composerIntroduction={invite ? <FirstUseIntroduction /> : undefined}
      composerExamples={invite ? <FirstUseExamples target={target} /> : undefined}
      takeStarterPrompt={takeStarterPrompt}
      conversationOwner={owner} resetKey={owner ?? ""}
      composer={{ canAttach: context.data?.lifecycle === "open", disabled: !takesMessages(context.data), draftScope: owner ?? "", error: send.error, onSend: (snapshot) => send.mutateAsync(snapshot), placeholder: "", sending: send.isPending, target: { connectionId: target.connectionId, contextId: target.contextId, channelId: channel.channel_id } }}
      heading={null}
      density={density}
      onDensityChange={setDensity}
      extraFlowRows={extraFlowRows}
      orderKeyByMessageId={orderKeyByMessageId}
      onOpenDestination={openFlowDestination}
      flowNotes={flowNotes}
      surfaceError={activeFeed.error}
      emptyState={null}
      events={events} loading={activeFeed.isPending} loadingOlder={activeFeed.isFetchingNextPage} historyExhausted={activeFeed.isSuccess && !activeFeed.isPlaceholderData && !activeFeed.hasNextPage} hasOlder={activeFeed.hasNextPage && !activeFeed.isFetchNextPageError} onLoadOlder={() => { void activeFeed.fetchNextPage(); }}
      interactionContext={{ contextId: target.contextId, api }}
      processingState={send.isPending ? "sending" : processingStateOf(presented)}
      processingLabel={presented?.label}
      onJumpToOriginatingCodeRun={jumpCodeRun} onOpenReceivingInference={(contextId, inferenceId) => onNavigate({ connectionId: target.connectionId, contextId, inferenceId }, "records", { kind: "inference" })}
      onJumpToSenderContext={(contextId) => onNavigate({ connectionId: target.connectionId, contextId, inferenceId: null }, "progress")}
      onJumpToSenderFile={(origin, path) => onNavigate({ connectionId: target.connectionId, contextId: origin.context_id, inferenceId: origin.inference_id }, "files", { kind: "file", root: "workspace", path })}
      onJumpToWorkItem={(workItemId) => onNavigate(target, "progress", { kind: "work_item", workItemId })}
      onOpenReplyThread={(messageId) => onNavigate(target, "conversation", { kind: "thread", channelId: channel.channel_id, messageId })}
      scrollToMessageId={openAtLatest ? null : messageFocus?.messageId ?? historyMessage ?? unreadFocus}
      onScrollToLatest={openAtLatest ? () => {
        setLandedArrival(arrivalKey);
        if (requestsLatest) onNavigate(target, "conversation", { kind: "channel", channelId: channel.channel_id });
      } : undefined}
      onMessageLocated={(messageId) => {
        setLandedArrival(arrivalKey);
        setHistoryMessage((pending) => pending === messageId ? null : pending);
        if (focus?.kind === "message" && focus.messageId === messageId) onNavigate(target, "conversation", { kind: "channel", channelId: focus.channelId });
      }}
      onMessageSeen={seen} unread={unread}
      replyAnchor={reply} onSelectReplyAnchor={setReply}
      thread={anchor === null ? undefined : { anchorMessageId: anchor, events: threadEvents, error: thread.error, loading: thread.isPending, hasMore: thread.hasNextPage, loadingMore: thread.isFetchingNextPage, onLoadMore: () => { void thread.fetchNextPage(); }, onClose: () => onNavigate(target, "conversation", { kind: "channel", channelId: channel.channel_id }), onRetry: () => { void thread.refetch(); } }}
    />
    </MessageReferenceContext.Provider>
    </Stack></Activity>
    {historyOpen ? <Row as="section" gap="normal" className="personal-conversation-history" aria-label={t("personal.conversationHistory")}>
      <Cluster as="header" wrap="nowrap" gap="normal" className="personal-conversation-history-header"><Button variant="icon" aria-label={t("personal.backToConversation")} onClick={() => setHistoryOpen(false)}><ArrowLeft aria-hidden="true" size={16} /></Button><strong>{t("personal.conversationHistory")}</strong></Cluster>
      <TextField value={historySearch} onChange={setHistorySearch} label={t("personal.searchConversationHistory")} />
      <Text as="p" role="supporting" className="product-section-metadata">{t("personal.historyLoadedOnly")}</Text>
      <div className="personal-conversation-history-results">
      {messages.isPending ? <LoadingIndicator /> : null}
      {messages.isSuccess && events.filter((event) => event.body.toLocaleLowerCase().includes(historySearch.toLocaleLowerCase())).length === 0 ? <p role="status">{t(historySearch === "" ? "personal.historyEmpty" : "personal.historyNoMatches")}</p> : null}
      {events.filter((event) => event.body.toLocaleLowerCase().includes(historySearch.toLocaleLowerCase())).map((event) => <Button variant="row" key={event.id} onClick={() => { setHistoryMessage(event.messageId); setHistoryOpen(false); }}><small>{event.sentAtLabel}</small><span>{event.body}</span></Button>)}
      {messages.hasNextPage ? <Button variant="ghost" disabled={messages.isFetchingNextPage} onClick={() => { void messages.fetchNextPage(); }}>{t("personal.loadMoreMessages")}</Button> : null}
      {messages.isError ? <RetryableFailure connectionId={target.connectionId} failure={messages.error} onRetry={() => { void messages.refetch(); }} /> : null}
      </div>
    </Row> : null}
  </Stack>;
}

/** Every Run that failed for good: those the loaded Messages were taken in by, and the one the runtime still retries. */
function failedRunIds(events: readonly ChannelChatEventViewModel[], retryableRunId: string | null): string[] {
  const failed = new Set(events.flatMap((event) => event.runInboxDeliveries.filter((delivery) => delivery.runFailed).map((delivery) => delivery.inferenceId)));
  if (retryableRunId !== null) failed.add(retryableRunId);
  return [...failed];
}

/** The newest Message the Run took in or sent: where its failure reads in the conversation. */
function runMessageId(events: readonly ChannelChatEventViewModel[], inferenceId: string): string | null {
  let found: ChannelChatEventViewModel | null = null;
  for (const event of events) {
    const belongs = event.originatingCodeRun?.inference_id === inferenceId || event.runInboxDeliveries.some(delivery => delivery.inferenceId === inferenceId);
    if (belongs && (found === null || event.sentAt >= found.sentAt)) found = event;
  }
  return found?.messageId ?? null;
}
