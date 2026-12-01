import type { ComposerPendingAttachment } from "./pendingAttachments";
import type { ReplyQuoteView } from "./ReplyQuote";

export type ChannelComposerTarget = Readonly<{ connectionId: string; contextId: string; channelId: string }>;

export type ChannelSendSnapshot = {
  attachments: readonly ComposerPendingAttachment[];
  message: string;
  // The parent as the composer showed it when the send took it.
  replyAnchor: ReplyQuoteView | null;
  target: ChannelComposerTarget;
};

export type ChannelComposerModel = {
  canAttach: boolean;
  disabled: boolean;
  // The conversation the draft is being written in. The draft itself is this
  // surface's own state, so a keystroke re-renders the composer and not the
  // host that builds the conversation; each scope's text is kept in this browser.
  draftScope: string;
  error: unknown;
  onSend: (snapshot: ChannelSendSnapshot) => Promise<{ message_id: string } | void> | void;
  placeholder: string;
  sending: boolean;
  target: ChannelComposerTarget | null;
};

