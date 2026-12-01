import { Grid, Text } from "@/primitives/StyleUtilities";
import { X } from "@phosphor-icons/react";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { plainMessagePreview } from "@/primitives/MarkdownBlock";

/** What a reply answers, in the one shape every position renders it from. */
export type ReplyQuoteView = {
  messageId: string;
  preview: string;
  senderDisplayName: string;
};

/**
 * The quote for a Message still being written, built from the conversation event
 * the operator selected. A sent Message never goes through here: its parent
 * arrives projected, because the parent it answers is routinely outside every
 * page the client holds.
 */
export function replyQuoteFromEvent(event: ChannelChatEventViewModel): ReplyQuoteView {
  return {
    messageId: event.messageId,
    preview: event.body || t("chat.replyThread.attachmentMessage"),
    senderDisplayName: event.senderName ?? "",
  };
}

/**
 * One reply quote, in three positions: above a composer draft, inside the bubble
 * of a Message that answers another, and as a thread panel's anchor statement.
 * `label` is what the position says about the quote; the quote itself is the
 * same component everywhere so the three cannot drift apart.
 */
export function ReplyQuote({
  className,
  label,
  onDismiss,
  onOpenReplyThread,
  quote,
}: {
  className?: string;
  label?: string;
  onDismiss?: () => void;
  onOpenReplyThread?: (messageId: string) => void;
  quote: ReplyQuoteView;
}) {
  const quoteCopy = (
    <>
      <Text role="label" tone="loud" className="chat-reply-quote-sender">
        {label ?? quote.senderDisplayName}
      </Text>
      <Text role="supporting" className="chat-reply-quote-preview">{plainMessagePreview(quote.preview)}</Text>
    </>
  );
  return (
    <Grid columns="implicit" className={`chat-reply-quote${className === undefined ? "" : ` ${className}`}`}>
      {onOpenReplyThread === undefined ? (
        <Grid columns="implicit" gap="tight" className="chat-reply-quote-copy">{quoteCopy}</Grid>
      ) : (
        <Grid as={Button} columns="implicit" gap="tight"
          aria-label={t("chat.channelThread.replyHistory")}
          className="chat-reply-quote-copy chat-reply-quote-open"
          onClick={() => onOpenReplyThread(quote.messageId)}
          variant="row"
        >
          {quoteCopy}
        </Grid>
      )}
      {onDismiss === undefined ? null : (
        <Button
          aria-label={t("chat.replyThread.cancelReply")}
          className="chat-reply-quote-dismiss"
          onClick={onDismiss}
          variant="row"
        >
          <X size={12} weight="bold" />
        </Button>
      )}
    </Grid>
  );
}
