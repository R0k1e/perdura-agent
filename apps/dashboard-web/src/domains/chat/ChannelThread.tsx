import { Grid, Inline, Row } from "@/primitives/StyleUtilities";
import type { ApiClient } from "@/infra/platform/apiClient";
import type { InteractionContext } from "./InteractionCards";
import type { DashboardCodeRunRefOutput } from "@/generated/ui/schemas";
import type { ReactNode } from "react";
import {
  type ChannelAttachmentViewModel,
  type ChannelChatEventViewModel,
} from "./channelChatViewModel";
import { t } from "@/infra/i18n/t";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { InteractionCard, InteractionReplyCard } from "./InteractionCards";
import { isSandboxApproval } from "./SandboxApprovalCard";
import { ChatBubble } from "./ChatBubble";
import { ReplyQuote } from "./ReplyQuote";
import { MessageProvenanceFooter } from "./MessageProvenanceFooter";
import { messageCopyText } from "./messageCopyText";
import { MessageFileBody } from "./MessageFileBody";
import { ChannelAttachment } from "./ChannelAttachment";
import { senderAvatar } from "./senderAvatar";

export function ChannelThread({
  events,
  interactionContext,
  onJumpToOriginatingCodeRun,
  onOpenReceivingInference,
  onJumpToWorkItem,
  onJumpToSenderFile,
  onJumpToSenderContext,
  onOpenReplyThread,
  onReplyMessage,
  canReply = false,
  threadRootMessageId,
}: {
  events: ChannelChatEventViewModel[];
  interactionContext?: InteractionContext;
  onJumpToOriginatingCodeRun?: (codeRun: DashboardCodeRunRefOutput) => void;
  onOpenReceivingInference?: (contextId: string, inferenceId: string) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  // Both receive the sending Task's identity: a body link names a path inside that
  // Task's own workdir, and the avatar names the Task itself.
  onJumpToSenderFile?: (origin: DashboardCodeRunRefOutput, workdirPath: string) => void;
  onJumpToSenderContext?: (contextId: string) => void;
  onOpenReplyThread?: (messageId: string) => void;
  onReplyMessage?: (event: ChannelChatEventViewModel) => void;
  canReply?: boolean;
  // In a thread view the root is the subject, so a reply that answers it does not
  // restate it. Absent in a conversation, where nothing is the subject.
  threadRootMessageId?: string;
}) {
  const { requests, responsesByRequest, approvalChecklists } = buildThreadRowIndex(events);
  const context: ThreadRowContext = {
    interactionContext,
    onJumpToOriginatingCodeRun,
    onOpenReceivingInference,
    onJumpToWorkItem,
    onJumpToSenderFile,
    onJumpToSenderContext,
    onOpenReplyThread,
    onReplyMessage,
    threadRootMessageId,
    canReply,
    requests,
    responsesByRequest,
    approvalChecklists,
  };
  // The wrapper carries the DOM anchor a cross-surface jump locates. Anchoring
  // the row rather than the bubble is what makes it structural: a new row kind
  // cannot render without one. A folded duplicate response renders nothing, and
  // gets no wrapper either — an empty anchor would scroll a jump to blank space.
  return (
    <Grid columns="single" gap="tight" className="chat-thread-list">
      {events.map((event) => renderMessageThreadRow(event, context))}
    </Grid>
  );
}

// One request keyed by the message it was asked in, and every response that
// answered it, keyed by what it replied to. `ChannelFlow` (the merged flow
// this same index feeds) computes it over the identical message-only slice of
// its rows, so a request and its replies resolve through one authority
// whichever density is showing.
export function buildThreadRowIndex(events: readonly ChannelChatEventViewModel[]): {
  requests: Map<string, ChannelChatEventViewModel>;
  responsesByRequest: Map<string, ChannelChatEventViewModel[]>;
  approvalChecklists: ApprovalChecklists;
} {
  const requests = new Map(
    events.flatMap((event) =>
      event.interactionRequest === null ? [] : [[event.messageId, event] as const],
    ),
  );
  const responsesByRequest = new Map<string, ChannelChatEventViewModel[]>();
  for (const event of events) {
    if (event.interactionResponse === null || event.replyToMessageId === null) {
      continue;
    }
    const existing = responsesByRequest.get(event.replyToMessageId) ?? [];
    responsesByRequest.set(event.replyToMessageId, [...existing, event]);
  }
  return { requests, responsesByRequest, approvalChecklists: approvalChecklistsOf(events, responsesByRequest) };
}

/**
 * Unanswered sandbox approvals of one Run, gathered on the first one's card.
 * `members` holds each first card's later requests; `joined` names those
 * later requests, which draw nothing of their own.
 */
export type ApprovalChecklists = Readonly<{
  members: ReadonlyMap<string, readonly ChannelChatEventViewModel[]>;
  joined: ReadonlySet<string>;
}>;

function approvalChecklistsOf(
  events: readonly ChannelChatEventViewModel[],
  responsesByRequest: ReadonlyMap<string, readonly ChannelChatEventViewModel[]>,
): ApprovalChecklists {
  const heads = new Map<string, string>();
  const members = new Map<string, ChannelChatEventViewModel[]>();
  const joined = new Set<string>();
  for (const event of events) {
    const request = event.interactionRequest;
    const inferenceId = event.interactionOwner?.inference_id;
    if (
      request?.intent !== "approval" ||
      inferenceId === undefined ||
      inferenceId === null ||
      !isSandboxApproval(request) ||
      event.interactionLifecycle?.state !== "awaiting_response" ||
      (responsesByRequest.get(event.messageId)?.length ?? 0) > 0
    ) {
      continue;
    }
    const head = heads.get(inferenceId);
    if (head === undefined) {
      heads.set(inferenceId, event.messageId);
      members.set(event.messageId, []);
      continue;
    }
    members.get(head)?.push(event);
    joined.add(event.messageId);
  }
  return { members, joined };
}

// A second response to one request is folded into the first one's card, and a
// settled approval's request into the one decision row its response draws, so
// neither draws anything of its own.
export function isFoldedMessage(
  event: ChannelChatEventViewModel,
  responsesByRequest: ReadonlyMap<string, readonly ChannelChatEventViewModel[]>,
  approvalChecklists?: ApprovalChecklists,
): boolean {
  if (event.interactionRequest?.intent === "approval") {
    return (responsesByRequest.get(event.messageId)?.length ?? 0) > 0 || (approvalChecklists?.joined.has(event.messageId) ?? false);
  }
  if (event.interactionRequest !== null || event.interactionResponse === null) {
    return false;
  }
  const siblings = event.replyToMessageId === null
    ? []
    : responsesByRequest.get(event.replyToMessageId) ?? [];
  return siblings.length > 1 && siblings[0]?.messageId !== event.messageId;
}

// The one wrapper a cross-surface jump anchors on (`data-chat-message-id`), shared
// by `ChannelThread` and `ChannelFlow` so a message-shaped row carries an identical
// DOM anchor in both densities. A folded duplicate response renders nothing, and
// gets no wrapper either — an empty anchor would scroll a jump to blank space.
export function renderMessageThreadRow(
  event: ChannelChatEventViewModel,
  context: ThreadRowContext,
): ReactNode {
  const row = isFoldedMessage(event, context.responsesByRequest, context.approvalChecklists) ? null : renderThreadRow(event, context);
  if (row === null) {
    return null;
  }
  return (
    <Grid columns="single" gap="0" className="chat-thread-row" data-chat-message-id={event.messageId} key={event.id}>
      {row}
    </Grid>
  );
}

export type ThreadRowContext = {
  interactionContext?: InteractionContext;
  onJumpToOriginatingCodeRun?: (codeRun: DashboardCodeRunRefOutput) => void;
  onOpenReceivingInference?: (contextId: string, inferenceId: string) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  onJumpToSenderFile?: (origin: DashboardCodeRunRefOutput, workdirPath: string) => void;
  onJumpToSenderContext?: (contextId: string) => void;
  onOpenReplyThread?: (messageId: string) => void;
  onReplyMessage?: (event: ChannelChatEventViewModel) => void;
  canReply: boolean;
  threadRootMessageId?: string;
  requests: Map<string, ChannelChatEventViewModel>;
  responsesByRequest: Map<string, ChannelChatEventViewModel[]>;
  approvalChecklists?: ApprovalChecklists;
};

export function renderThreadRow(
  event: ChannelChatEventViewModel,
  context: ThreadRowContext,
): ReactNode {
  const {
    interactionContext,
    onJumpToOriginatingCodeRun,
    onOpenReceivingInference,
    onJumpToWorkItem,
    onJumpToSenderFile,
    onJumpToSenderContext,
    onOpenReplyThread,
    onReplyMessage,
    canReply,
    threadRootMessageId,
    requests,
    responsesByRequest,
    approvalChecklists,
  } = context;
  // A request message is message-native: it renders as an interaction card
  // from its own projection data, with no task id or channel-name lookup.
  if (event.interactionRequest !== null) {
    if (interactionContext === undefined) throw new Error("An interactive Channel message requires its explicit owner and API capability");
    return (
      <InteractionCard
        checklist={approvalChecklists?.members.get(event.messageId) ?? []}
        context={interactionContext}
        event={event}
        footer={(
          <MessageProvenanceFooter
            copyText={messageCopyText(event)}
            event={event}
            onJumpToOriginatingCodeRun={onJumpToOriginatingCodeRun}
            onOpenReceivingInference={onOpenReceivingInference}
            onJumpToWorkItem={onJumpToWorkItem}
            onOpenReplyThread={onOpenReplyThread}
          />
        )}
      />
    );
  }
  if (event.interactionResponse !== null) {
    const parent = event.replyToMessageId === null
      ? null
      : requests.get(event.replyToMessageId) ?? null;
    const siblings = event.replyToMessageId === null
      ? []
      : responsesByRequest.get(event.replyToMessageId) ?? [];
    return (
      <InteractionReplyCard
        context={interactionContext ?? null}
        duplicateResponseIds={siblings.length > 1 ? siblings.map((item) => item.messageId) : []}
        event={event}
        footer={(
          <MessageProvenanceFooter
            copyText={messageCopyText(event, parent)}
            event={event}
            onJumpToOriginatingCodeRun={onJumpToOriginatingCodeRun}
            onOpenReceivingInference={onOpenReceivingInference}
            onJumpToWorkItem={onJumpToWorkItem}
            onOpenReplyThread={onOpenReplyThread}
          />
        )}
        onOpenReplyThread={onOpenReplyThread}
        parent={parent}
      />
    );
  }
  return (
    <MessageEventRow
      api={interactionContext?.api}
      event={event}
      onJumpToOriginatingCodeRun={onJumpToOriginatingCodeRun}
      onOpenReceivingInference={onOpenReceivingInference}
      onJumpToWorkItem={onJumpToWorkItem}
      onJumpToSenderFile={onJumpToSenderFile}
      onJumpToSenderContext={onJumpToSenderContext}
      onOpenReplyThread={onOpenReplyThread}
      onReplyMessage={onReplyMessage}
      canReply={canReply && event.interactionRequest === null && event.interactionResponse === null}
      threadRootMessageId={threadRootMessageId}
    />
  );
}

function MessageEventRow({
  api,
  event,
  onJumpToOriginatingCodeRun,
  onOpenReceivingInference,
  onJumpToWorkItem,
  onJumpToSenderFile,
  onJumpToSenderContext,
  onOpenReplyThread,
  onReplyMessage,
  canReply = false,
  threadRootMessageId,
}: {
  api: ApiClient | undefined;
  event: ChannelChatEventViewModel;
  onJumpToOriginatingCodeRun?: (codeRun: DashboardCodeRunRefOutput) => void;
  onOpenReceivingInference?: (contextId: string, inferenceId: string) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  onJumpToSenderFile?: (origin: DashboardCodeRunRefOutput, workdirPath: string) => void;
  onJumpToSenderContext?: (contextId: string) => void;
  onOpenReplyThread?: (messageId: string) => void;
  onReplyMessage?: (event: ChannelChatEventViewModel) => void;
  canReply?: boolean;
  threadRootMessageId?: string;
}) {
  const senderAvatarLabel = senderAvatar(event);
  const senderContextId = event.senderContextId ?? null;
  const quotedParent =
    event.replyParent === null || event.replyParent.message_id === threadRootMessageId
      ? null
      : event.replyParent;

  return (
    <ChatBubble
      footer={
        <MessageProvenanceFooter
          copyText={messageCopyText(event)}
          event={event}
          onJumpToOriginatingCodeRun={onJumpToOriginatingCodeRun}
          onOpenReceivingInference={onOpenReceivingInference}
          onJumpToWorkItem={onJumpToWorkItem}
          onOpenReplyThread={onOpenReplyThread}
          onReplyMessage={onReplyMessage}
          canReply={canReply && event.interactionRequest === null && event.interactionResponse === null}
        />
      }
      kind={event.kind}
      quote={
        quotedParent === null ? undefined : (
          <ReplyQuote
            onOpenReplyThread={onOpenReplyThread}
            quote={{
              messageId: quotedParent.message_id,
              preview: interactionTitle(quotedParent.preview),
              senderDisplayName: quotedParent.sender_display_name,
            }}
          />
        )
      }
      senderIdentity={
        event.senderName !== null && senderAvatarLabel !== null
          ? {
              avatarLabel: senderAvatarLabel,
              name: event.senderName,
              isOperator: event.senderIsOperator,
              sourceLabel: event.senderSourceLabel,
              avatarAction:
                senderContextId === null || onJumpToSenderContext === undefined
                  ? undefined
                  : {
                      label: t("chat.channelThread.jumpToSenderContext", {
                        sender: event.senderName,
                      }),
                      onActivate: () => onJumpToSenderContext(senderContextId),
                    },
            }
          : undefined
      }
      attachments={<AttachmentList api={api} attachments={event.attachments} />}
    >
      {event.body === "" && !event.tagLabel ? null : (
        <Grid columns="single" gap="tight" className="chat-message-copy">
          <MessageBody
            body={event.body}
            kind={event.kind}
            onJumpToSenderFile={onJumpToSenderFile}
            fileOrigin={event.originatingCodeRun}
          />
          {event.tagLabel ? <Inline as="span" align="center" className="perdura-text-tag perdura-text-regular ch-req">{event.tagLabel}</Inline> : null}
        </Grid>
      )}
    </ChatBubble>
  );
}

// An Agent authors Markdown deliberately. A person typing into the composer writes
// punctuation without meaning it as markup, and a system notice is generated copy —
// so the sender decides, and identical text renders identically for a given sender.
// Nothing inspects the body to make this choice.
function MessageBody({
  body,
  kind,
  onJumpToSenderFile,
  fileOrigin,
}: {
  body: string;
  kind: ChannelChatEventViewModel["kind"];
  onJumpToSenderFile?: (origin: DashboardCodeRunRefOutput, workdirPath: string) => void;
  fileOrigin: DashboardCodeRunRefOutput | null;
}) {
  if (body === "") {
    return null;
  }
  if (kind !== "agent") {
    return <strong>{body}</strong>;
  }
  return <MessageFileBody body={body} origin={fileOrigin} onWorkspaceFile={onJumpToSenderFile} />;
}

function AttachmentList({
  api,
  attachments,
}: {
  api: ApiClient | undefined;
  attachments: ChannelAttachmentViewModel[];
}) {
  if (attachments.length === 0) {
    return null;
  }
  if (api === undefined) throw new Error("Message attachments require the Channel API capability");
  return (
    <Row gap="normal" className="chat-attachment-list">
      {attachments.map((attachment) => <ChannelAttachment key={attachment.id} api={api} attachment={attachment} />)}
    </Row>
  );
}
