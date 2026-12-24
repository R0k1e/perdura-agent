import { Inline, Text } from "@/primitives/StyleUtilities";
import type { DashboardCodeRunRefOutput } from "@/generated/ui/schemas";
import {
  ArrowBendUpLeft,
  ArrowElbowDownRight,
  ArrowUpRight,
  ChatCircleText,
  Check,
  CopySimple,
  HourglassMedium,
} from "@phosphor-icons/react";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import { Button } from "@/primitives/Button";
import { tooltip } from "@/primitives/tooltip";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { t } from "@/infra/i18n/t";

export function MessageProvenanceFooter({
  copyText,
  event,
  onJumpToOriginatingCodeRun,
  onOpenReceivingInference,
  onJumpToWorkItem,
  onOpenReplyThread,
  onReplyMessage,
  canReply = false,
}: {
  copyText: string | null;
  event: ChannelChatEventViewModel;
  onJumpToOriginatingCodeRun?: (codeRun: DashboardCodeRunRefOutput) => void;
  onOpenReceivingInference?: (contextId: string, inferenceId: string) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  onOpenReplyThread?: (messageId: string) => void;
  // The whole event, not its id: whoever binds it needs the sender and body to
  // state what is being answered, and only this renderer has them in hand.
  onReplyMessage?: (event: ChannelChatEventViewModel) => void;
  canReply?: boolean;
}) {
  const { copied, copy } = useCopyToClipboard();
  const canJumpToOriginatingCodeRun =
    event.originatingCodeRun !== null && onJumpToOriginatingCodeRun !== undefined;
  const visibleRunInboxDeliveries =
    event.kind === "user" ? event.runInboxDeliveries : [];
  const replySummaryCount = event.replySummaryCount ?? null;
  const canOpenReplyThread =
    onOpenReplyThread !== undefined &&
    event.replyParent === null &&
    (replySummaryCount !== null || event.replyToMessageId !== null);

  return (
    <>
      <Text as="small" role="metadata" className="chat-bubble-time">{event.sentAtLabel}</Text>
      {canJumpToOriginatingCodeRun ? (
        <Button
          className="chat-bubble-nav"
          onClick={() => {
            if (event.originatingCodeRun !== null) {
              onJumpToOriginatingCodeRun(event.originatingCodeRun);
            }
          }}
          variant="row"
          {...tooltip(t("chat.channelThread.jumpToOriginatingCodeRun"), "top")}
        >
          <ArrowElbowDownRight size={13} weight="bold" />
        </Button>
      ) : null}
      {visibleRunInboxDeliveries.map((delivery) =>
        delivery.phase === "pending" ? (
          <Inline as="span" align="center" justify="center"
            className="chat-bubble-delivery is-pending"
            key={JSON.stringify([delivery.contextId, delivery.inferenceId])}
            {...tooltip(t("chat.channelThread.deliveryPending"), "top")}
          >
            <HourglassMedium size={13} weight="bold" />
          </Inline>
        ) : (
          <Button
            className="chat-bubble-nav"
            disabled={onOpenReceivingInference === undefined}
            key={JSON.stringify([delivery.contextId, delivery.inferenceId])}
            onClick={() => onOpenReceivingInference?.(delivery.contextId, delivery.inferenceId)}
            variant="row"
            {...tooltip(t("chat.channelThread.openReceivingInference"), "top")}
          >
            <ArrowElbowDownRight size={13} weight="bold" />
          </Button>
        ),
      )}
      {event.workItemIds.map((workItemId) => (
        <Button
          className="chat-bubble-nav"
          disabled={onJumpToWorkItem === undefined}
          key={workItemId}
          onClick={() => onJumpToWorkItem?.(workItemId)}
          variant="row"
          {...tooltip(t("chat.channelThread.jumpToWorkItem"), "top")}
        >
          <ArrowUpRight size={13} weight="bold" />
        </Button>
      ))}
      {canOpenReplyThread ? (
        <Button
          className="chat-bubble-nav chat-bubble-reply-history"
          onClick={() => onOpenReplyThread(event.messageId)}
          variant="row"
          {...tooltip(
            replySummaryCount === null
              ? t("chat.channelThread.replyHistory")
              : t("chat.channelThread.replyCount", { count: replySummaryCount }),
            "top",
          )}
        >
          <ChatCircleText size={13} weight="bold" />
          {replySummaryCount !== null ? (
            <span>{replySummaryCount}</span>
          ) : null}
        </Button>
      ) : null}
      {canReply && onReplyMessage !== undefined ? (
        <Button
          className="chat-bubble-nav chat-bubble-reply"
          onClick={() => onReplyMessage(event)}
          variant="row"
          {...tooltip(t("chat.channelThread.reply"), "top")}
        >
          <ArrowBendUpLeft size={13} weight="bold" />
        </Button>
      ) : null}
      {copyText === null ? null : (
        <Button
          aria-label={t("chat.channelThread.copyMessage")}
          className="chat-bubble-copy"
          onClick={() => copy(copyText)}
          variant="row"
        >
          {copied ? <Check size={13} /> : <CopySimple size={13} />}
        </Button>
      )}
    </>
  );
}
