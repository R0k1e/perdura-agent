import { Inline, Text } from "@/primitives/StyleUtilities";
import type { DashboardStepRefOutput } from "@/generated/ui/schemas";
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
  onJumpToOriginatingStep,
  onJumpToReceivingStep,
  onJumpToWorkItem,
  onOpenReplyThread,
  onReplyMessage,
  canReply = false,
}: {
  copyText: string | null;
  event: ChannelChatEventViewModel;
  onJumpToOriginatingStep?: (step: DashboardStepRefOutput) => void;
  onJumpToReceivingStep?: (step: DashboardStepRefOutput) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  onOpenReplyThread?: (messageId: string) => void;
  // The whole event, not its id: whoever binds it needs the sender and body to
  // state what is being answered, and only this renderer has them in hand.
  onReplyMessage?: (event: ChannelChatEventViewModel) => void;
  canReply?: boolean;
}) {
  const { copied, copy } = useCopyToClipboard();
  const canJumpToOriginatingStep =
    event.originatingStep !== null && onJumpToOriginatingStep !== undefined;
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
      {canJumpToOriginatingStep ? (
        <Button
          className="chat-bubble-nav"
          onClick={() => {
            if (event.originatingStep !== null) {
              onJumpToOriginatingStep(event.originatingStep);
            }
          }}
          variant="row"
          {...tooltip(t("chat.channelThread.jumpToOriginatingStep"), "top")}
        >
          <ArrowElbowDownRight size={13} weight="bold" />
        </Button>
      ) : null}
      {visibleRunInboxDeliveries.map((delivery) =>
        delivery.phase === "pending" ? (
          <Inline as="span" align="center" justify="center"
            className="chat-bubble-delivery is-pending"
            key={JSON.stringify([delivery.contextId, delivery.runId])}
            {...tooltip(t("chat.channelThread.deliveryPending"), "top")}
          >
            <HourglassMedium size={13} weight="bold" />
          </Inline>
        ) : delivery.stepId === null ? null : (
          <Button
            className="chat-bubble-nav"
            disabled={onJumpToReceivingStep === undefined || delivery.stepId === null}
            key={JSON.stringify([delivery.contextId, delivery.runId])}
            onClick={() => {
              if (delivery.stepId !== null) {
                onJumpToReceivingStep?.({ context_id: delivery.contextId, run_id: delivery.runId, step_id: delivery.stepId });
              }
            }}
            variant="row"
            {...tooltip(t("chat.channelThread.jumpToReceivingStep"), "top")}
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
