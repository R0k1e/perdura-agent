import {
  ChannelMessageView,
  type ApprovalRequestOutput,
  type ApprovalResponseOutput,
  type ChooseManyRequestOutput,
  type ChooseManyResponseOutput,
  type ChooseOneRequestOutput,
  type ChooseOneResponseOutput,
  type CollectInputRequestOutput,
  type CollectInputResponseOutput,
  type CollectSecretRequestOutput,
  type CollectSecretResponseOutput,
  type ConfirmationRequestOutput,
  type ConfirmationResponseOutput,
  type ChannelSenderIdentityOutput,
  type ChannelMessageViewOutput,
  type InteractionRequestLifecycleViewOutput,
} from "@/generated/ui/schemas";
import { getContextResourceUiApiV1ContextsContextIdResourcesResourceIdGetUrl } from "@/generated/ui/client";
import type { DashboardCodeRunRefOutput } from "@/generated/ui/schemas";
import { epochSecondsFromMillis, formatAbsoluteInstant } from "@/primitives/timeFormat";
import type { ContextTarget } from "@/app/contextTarget";
import { t } from "@/infra/i18n/t";
import { contextAgentName } from "./contextAgentName";

export type ChannelAttachmentViewModel = {
  id: string;
  kind: "image" | "file";
  meta: string;
  name: string;
  url: string;
};

export type ChannelRunInboxDeliveryViewModel = {
  phase: "pending" | "reserved" | "consumed";
  contextId: string;
  inferenceId: string;
  // The receiving Run failed and nothing will replace it by itself.
  runFailed: boolean;
};

export type InteractionRequestView =
  | ApprovalRequestOutput
  | ConfirmationRequestOutput
  | CollectInputRequestOutput
  | CollectSecretRequestOutput
  | ChooseOneRequestOutput
  | ChooseManyRequestOutput;

export type InteractionResponseView =
  | ApprovalResponseOutput
  | ConfirmationResponseOutput
  | CollectInputResponseOutput
  | CollectSecretResponseOutput
  | ChooseOneResponseOutput
  | ChooseManyResponseOutput;

export type ChannelChatEventViewModel = {
  attachments: ChannelAttachmentViewModel[];
  body: string;
  id: string;
  kind: "user" | "agent";
  messageKind: string;
  // What this Message answers, as the projection stated it — never reconstructed
  // from whichever pages happen to be loaded.
  replyParent: { message_id: string; sender_display_name: string; preview: string } | null;
  replyToMessageId: string | null;
  replySummaryCount?: number | null;
  senderKey: string | null;
  senderName: string | null;
  senderIsOperator?: boolean;
  senderSourceLabel?: string | null;
  senderKind?: string | null;
  // The Task that sent this Message, when one did. A relative link in the body and
  // the sender avatar both resolve against it; absent for the kernel.
  senderContextId?: string | null;
  senderAvatarLabel?: string | null;
  senderIsPersonalAgent?: boolean;
  sentAt: number;
  sentAtLabel: string;
  originatingCodeRun: DashboardCodeRunRefOutput | null;
  // Nobody answers the message, for its stored record is damaged.
  isUnanswered?: boolean;
  runInboxDeliveries: ChannelRunInboxDeliveryViewModel[];
  workItemIds: string[];
  tagLabel: string | null;
  interactionRequest: InteractionRequestView | null;
  // inference_id is null for a card a subscription raised; no Run owns it.
  interactionOwner: { context_id: string; inference_id: string | null } | null;
  interactionLifecycle: InteractionRequestLifecycleViewOutput | null;
  interactionResponse: InteractionResponseView | null;
  // Whether the response came from existing policy rather than a new operator grant.
  interactionDecision?: { answeredByPolicy: boolean } | null;
  channel: string;
  messageId: string;
};

export type ChannelEventOptions = {
  apiRootUrl: string;
  target: ContextTarget;
  workItemIdsByCodeRunId?: ReadonlyMap<string, readonly string[]>;
  personalContextId?: string | null;
  personalTitle?: string;
};

function fallbackAvatarLabel(name: string | null): string | null {
  if (name === null) {
    return null;
  }
  const cleanedName = name.trim();
  if (cleanedName === "") {
    return null;
  }
  const words = cleanedName.replace("_", " ").split(" ").filter((part) => part !== "");
  if (/\p{Script=Han}/u.test(words[0] ?? "")) return cleanedName.slice(0, 1);
  const initials = words.slice(0, 2).map((part) => part[0]).join("").toUpperCase();
  if (initials !== "") {
    return initials;
  }
  return cleanedName.slice(0, 2).toUpperCase();
}

function visibleSenderName(identity: ChannelSenderIdentityOutput, options: ChannelEventOptions): string | null {
  if (identity.is_operator) return t("chat.channelThread.you");
  const displayName = identity.endpoint_kind === "context" ? contextAgentName(identity.context_id ?? null, options.personalContextId, options.personalTitle) : identity.display_name.trim();
  if (displayName === "") {
    return null;
  }
  return displayName;
}

// `value` is a millisecond instant (`created_at * 1000`, or a locally
// stamped `Date.now()` for an optimistic echo — see `sentAt` below), so it
// converts through `epochSecondsFromMillis` at this one boundary before
// reaching the shared, epoch-seconds-only formatter. This used to have no
// guard at all: a `null`-shaped upstream value reached `new Date` directly
// and rendered "Invalid Date".
export function formatChannelChatTime(value: number): string {
  return formatAbsoluteInstant(epochSecondsFromMillis(value));
}

export function parseChannelDataText(data: ChannelMessageViewOutput["data"]): string {
  if (data.kind === "text") {
    return data.text;
  }
  if (data.kind === "media") {
    return data.caption;
  }
  if (data.kind === "interaction_request") {
    if (data.request.intent === "approval") {
      return data.request.permissions.map((permission) => permission.reason).join("\n");
    }
    return data.request.body;
  }
  return "";
}

export function parseSerializedChannelMessage(
  value: string,
): ChannelMessageViewOutput | null {
  const trimmedValue = value.trim();
  if (trimmedValue === "") {
    return null;
  }
  try {
    const parsedMessage = ChannelMessageView.safeParse(JSON.parse(trimmedValue));
    return parsedMessage.success ? parsedMessage.data : null;
  } catch {
    return null;
  }
}

function toChannelAttachments(
  apiRootUrl: string,
  target: ContextTarget,
  message: ChannelMessageViewOutput,
): ChannelAttachmentViewModel[] {
  return (message.attachments ?? []).map((attachment) => ({
    id: attachment.resource_id,
    kind: attachment.media_type.startsWith("image/") ? "image" : "file",
    meta: attachment.media_type,
    name: attachment.name,
    url: new URL(
      getContextResourceUiApiV1ContextsContextIdResourcesResourceIdGetUrl(
        target.contextId,
        attachment.resource_id,
      ),
      apiRootUrl,
    ).toString(),
  }));
}

export function toChannelChatEvent(
  message: ChannelMessageViewOutput,
  options: ChannelEventOptions,
): ChannelChatEventViewModel {
  const sentAt = message.created_at * 1000;
  const meta = message.meta;
  const data = message.data;
  const parent = meta.reply_parent;
  const replyParent = parent === null || parent === undefined ? null : { message_id: parent.message_id, preview: parent.preview, sender_display_name: visibleSenderName(parent.sender_identity, options) ?? "" };
  const replySummaryCount = meta.reply_summary?.reply_count ?? null;
  const senderIdentity = meta.sender_identity;
  const senderKey = senderIdentity.endpoint_id;
  const senderName = visibleSenderName(senderIdentity, options);
  const senderKind = senderIdentity.endpoint_kind;
  const senderContextId = senderIdentity.context_id ?? null;
  const senderAvatarLabel = fallbackAvatarLabel(senderName) ?? senderIdentity.avatar_label;
  const senderSourceLabel = senderIdentity.is_operator ? null : senderIdentity.transport_label;
  const rowKind = senderIdentity.is_user ? "user" : "agent";
  return {
    attachments: toChannelAttachments(options.apiRootUrl, options.target, message),
    body: parseChannelDataText(data),
    id: `channel:${message.message_id}`,
    kind: rowKind,
    messageKind: meta.name,
    replyParent,
    replyToMessageId: replyParent?.message_id ?? null,
    replySummaryCount,
    senderKey,
    senderName,
    senderIsOperator: senderIdentity.is_operator,
    senderSourceLabel,
    senderKind,
    senderContextId,
    senderAvatarLabel,
    senderIsPersonalAgent: senderKind === "context" && senderContextId !== null && senderContextId === options.personalContextId,
    sentAt,
    sentAtLabel: formatChannelChatTime(sentAt),
    originatingCodeRun: meta.origin,
    isUnanswered: message.unreadable != null,
    runInboxDeliveries: message.inference_inbox_deliveries.map((delivery) => ({
      phase: delivery.phase,
      contextId: delivery.context_id,
      inferenceId: delivery.inference_id,
      runFailed: delivery.inference_failed,
    })),
    workItemIds:
      meta.origin === null
        ? []
        : [...(options.workItemIdsByCodeRunId?.get(JSON.stringify([meta.origin.context_id, meta.origin.inference_id, meta.origin.code_run_id])) ?? [])],
    tagLabel: data.kind === "interaction_request" ? "interaction" : null,
    interactionRequest: data.kind === "interaction_request" ? data.request : null,
    interactionOwner: data.kind === "interaction_request" ? { context_id: data.context_id, inference_id: data.inference_id } : null,
    interactionLifecycle: data.kind === "interaction_request" ? data.lifecycle : null,
    interactionResponse: data.kind === "interaction_response" ? data.response : null,
    interactionDecision: data.kind === "interaction_response" ? { answeredByPolicy: data.answered_by_policy ?? false } : null,
    channel: message.channel,
    messageId: message.message_id,
  };
}

// Canonically answerable requests, excluding exact replies already observed.
export function pendingInteractionMessageIds(
  events: readonly ChannelChatEventViewModel[],
): string[] {
  const resolvedMessageIds = new Set(
    events.flatMap((event) =>
      event.replyToMessageId === null ? [] : [event.replyToMessageId],
    ),
  );
  return events
    .filter(
      (event) =>
        event.interactionRequest !== null &&
        event.interactionLifecycle?.state === "awaiting_response" &&
        !resolvedMessageIds.has(event.messageId),
    )
    .map((event) => event.messageId);
}
