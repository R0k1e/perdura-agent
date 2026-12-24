import { Cluster, Grid } from "@/primitives/StyleUtilities";
import type { InteractionContext } from "./InteractionCards";
import type { DashboardCodeRunRefOutput } from "@/generated/ui/schemas";
import { useState, type FormEvent } from "react";
import { ArrowClockwise, ArrowUp } from "@phosphor-icons/react";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import { ChannelThread } from "./ChannelThread";
import { AsideDismissButton } from "@/primitives/AsideDismissButton";
import { ComposerControls } from "@/primitives/DashboardLayout";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { tooltip } from "@/primitives/tooltip";

export type ReplyThreadPanelState = {
  anchorMessageId: string;
  events: ChannelChatEventViewModel[];
  loading: boolean;
  error: unknown;
  onClose: () => void;
  onRetry: () => void;
  hasMore?: boolean;
  loadingMore?: boolean;
  onLoadMore?: () => void;
};

export function ReplyThreadPanel({
  state,
  interactionContext,
  canReply,
  onJumpToOriginatingCodeRun,
  onOpenReceivingInference,
  onJumpToWorkItem,
  onJumpToSenderFile,
  onJumpToSenderContext,
  onOpenReplyThread,
  onReplyMessage,
  onSubmitReply,
}: {
  state: ReplyThreadPanelState;
  interactionContext?: InteractionContext;
  canReply: boolean;
  onJumpToOriginatingCodeRun?: (codeRun: DashboardCodeRunRefOutput) => void;
  onOpenReceivingInference?: (contextId: string, inferenceId: string) => void;
  onJumpToWorkItem?: (workItemId: string) => void;
  onJumpToSenderFile?: (origin: DashboardCodeRunRefOutput, workdirPath: string) => void;
  onJumpToSenderContext?: (contextId: string) => void;
  onOpenReplyThread?: (messageId: string) => void;
  onReplyMessage?: (event: ChannelChatEventViewModel) => void;
  onSubmitReply?: (message: string) => Promise<void> | void;
}) {
  // The thread arrives root-first, and every descendant after it in the order the
  // runtime committed them — across branches, not grouped by which one they hang
  // from. What each reply answers is carried by its own quote instead.
  const [root, ...replies] = state.events;
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const canCompose = canReply && onSubmitReply !== undefined;

  async function submitReply(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    const message = draft.trim();
    if (!canCompose || message === "" || sending) {
      return;
    }
    setSending(true);
    try {
      await onSubmitReply(message);
      setDraft("");
    } finally {
      setSending(false);
    }
  }
  return (
    <Grid as="aside" columns="implicit" className="reply-thread-panel" aria-label={t("chat.replyThread.title")}>
      <Grid as="header" columns="implicit" gap="tight" className="reply-thread-panel-head">
        <AsideDismissButton
          backLabel={t("chat.replyThread.back")}
          closeLabel={t("chat.replyThread.close")}
          onDismiss={state.onClose}
        />
        {/* What the panel is, and whose message it hangs from. Without the second
            line a thread whose replies are already on screen is the conversation
            again, which is how it read as nothing having opened. */}
        <Grid columns="single" gap="0" className="reply-thread-panel-head-copy">
          <span className="reply-thread-panel-kicker">{t("chat.replyThread.title")}</span>
          {root === undefined ? null : (
            <strong>
              {t("chat.replyThread.anchoredIn", {
                sender: root.senderName ?? "",
                time: root.sentAtLabel,
              })}
            </strong>
          )}
        </Grid>
        {replies.length === 0 ? null : (
          <span className="reply-thread-panel-count">
            {t(state.hasMore ? "chat.replyThread.loadedCount" : "chat.channelThread.replyCount", { count: replies.length })}
          </span>
        )}
      </Grid>
      <Grid columns="single" gap="normal" className="reply-thread-panel-body">
        {state.loading ? (
          <Grid columns="implicit" gap="normal" className="reply-thread-skeleton" aria-label={t("chat.replyThread.loading")}>
            <span />
            <span />
            <span />
          </Grid>
        ) : root === undefined && state.error !== null && state.error !== undefined ? (
          <Grid columns="implicit" gap="normal" className="perdura-text-supporting reply-thread-error">
            <FailureNote failure={state.error} />
            <Button onClick={state.onRetry} variant="row">
              <ArrowClockwise size={15} />
              {t("chat.replyThread.retry")}
            </Button>
          </Grid>
        ) : root === undefined ? null : (
          <>
            <Grid as="section" columns="implicit" gap="normal" className="reply-thread-root">
              <Cluster as="span" wrap="nowrap" gap="normal" className="reply-thread-section-label">
                {t("chat.replyThread.originalMessage")}
              </Cluster>
              <ChannelThread
                canReply={canReply}
                events={[root]}
                interactionContext={interactionContext}
                onJumpToOriginatingCodeRun={onJumpToOriginatingCodeRun}
                onOpenReceivingInference={onOpenReceivingInference}
                onJumpToWorkItem={onJumpToWorkItem}
                onJumpToSenderFile={onJumpToSenderFile}
                onJumpToSenderContext={onJumpToSenderContext}
                onOpenReplyThread={onOpenReplyThread}
                onReplyMessage={onReplyMessage}
              />
            </Grid>
            {replies.length === 0 ? (
              <Grid as="p" columns="implicit" gap="normal" className="perdura-text-supporting reply-thread-empty">{t("chat.replyThread.noReplies")}</Grid>
            ) : (
              <Grid as="section" columns="implicit" gap="normal" className="reply-thread-replies">
                <Cluster as="span" wrap="nowrap" gap="normal" className="reply-thread-section-label">
                  {t("chat.replyThread.repliesInOrder")}
                </Cluster>
                <ChannelThread
                  canReply={canReply}
                  events={replies}
                  interactionContext={interactionContext}
                  onJumpToOriginatingCodeRun={onJumpToOriginatingCodeRun}
                  onOpenReceivingInference={onOpenReceivingInference}
                  onJumpToWorkItem={onJumpToWorkItem}
                  onJumpToSenderFile={onJumpToSenderFile}
                  onJumpToSenderContext={onJumpToSenderContext}
                  onOpenReplyThread={onOpenReplyThread}
                  onReplyMessage={onReplyMessage}
                  threadRootMessageId={root.messageId}
                />
              </Grid>
            )}
          </>
        )}
        {root !== undefined && state.error !== null && state.error !== undefined ? <Grid columns="implicit" gap="normal" className="perdura-text-supporting reply-thread-error">
          <FailureNote failure={state.error} />
          <Button onClick={state.onRetry} variant="row">{t("chat.replyThread.retry")}</Button>
        </Grid> : null}
        {root !== undefined && state.hasMore ? <div role="status">
          <p>{t("chat.replyThread.incomplete")}</p>
          <Button variant="ghost" disabled={state.loadingMore} onClick={state.onLoadMore}>{t("chat.replyThread.loadMore")}</Button>
        </div> : null}
      </Grid>
      {canCompose ? (
        <ComposerControls className="reply-thread-composer" onSubmit={(event) => void submitReply(event)}>
          <textarea
            aria-label={t("chat.replyThread.title")}
            className="task-chat-textarea"
            disabled={sending}
            onChange={(event) => setDraft(event.currentTarget.value)}
            placeholder={t("chat.replyThread.placeholder")}
            rows={2}
            value={draft}
          />
          <Button
            className="task-chat-send"
            disabled={sending || draft.trim() === ""}
            type="submit"
            variant="row"
            {...tooltip(t("chat.channelChatSurface.sendMessage"), "top")}
          >
            <ArrowUp size={16} weight="bold" />
          </Button>
        </ComposerControls>
      ) : null}
    </Grid>
  );
}
