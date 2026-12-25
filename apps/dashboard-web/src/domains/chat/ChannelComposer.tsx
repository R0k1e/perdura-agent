import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { useState } from "react";
import { ArrowUp, File, ListPlus, Paperclip, Plus, UploadSimple, X } from "@phosphor-icons/react";
import { ReplyQuote, type ReplyQuoteView } from "./ReplyQuote";
import type { ChannelComposerModel } from "./channelComposerModel";
import type { ChannelComposerController } from "./useChannelComposer";
import { formatByteSize } from "@/primitives/byteSize";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";
import { tooltip } from "@/primitives/tooltip";
import { AttachmentName, ComposerControls } from "@/primitives/DashboardLayout";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";

const EMPTY_DELEGATION = { args: "", goal: "" };

export function ChannelComposer({
  composer,
  controller,
  labelledBy,
  onSelectReplyAnchor,
  replyAnchor,
}: {
  composer: ChannelComposerModel;
  controller: ChannelComposerController;
  // The element naming whom the message goes to; it is the field's name when given.
  labelledBy?: string;
  onSelectReplyAnchor?: (anchor: ReplyQuoteView | null) => void;
  replyAnchor: ReplyQuoteView | null;
}) {
  const {
    attachmentMenuAnchorRef,
    attachmentMenuOpen,
    composerTextareaRef,
    delegationFormOpen,
    dispatching,
    draft,
    dropActive,
    fileInputRef,
    handleAttachmentChange,
    handleDragEnter,
    handleDragLeave,
    handleDragOver,
    handleDrop,
    handleSend,
    handleTextareaPaste,
    pendingAttachments,
    previewAttachment,
    removePendingAttachment,
    setAttachmentMenuOpen,
    setDelegationFormOpen,
    sendDelegationRequest,
    setDraft,
    setPreviewId,
  } = controller;
  // Kept while the menu is dismissed, so a half-written request is there again.
  const [delegation, setDelegation] = useState(EMPTY_DELEGATION);
  return (
    <>
      <Grid columns="implicit" gap="normal"
        className={`agent-message-composer${dropActive ? " is-drop-active" : ""}`}
        onDragEnter={handleDragEnter}
        onDragLeave={handleDragLeave}
        onDragOver={handleDragOver}
        onDrop={handleDrop}
      >
        <input
          className="task-chat-file-input"
          onChange={(event) => void handleAttachmentChange(event)}
          ref={fileInputRef}
          type="file"
          multiple
        />
        {replyAnchor === null ? null : (
          <ReplyQuote
            className="chat-reply-quote--composer"
            label={t("chat.replyThread.replyingTo", {
              sender: replyAnchor.senderDisplayName,
            })}
            onDismiss={() => onSelectReplyAnchor?.(null)}
            quote={replyAnchor}
          />
        )}
        {pendingAttachments.length > 0 ? (
          <Row gap="normal" className="chat-composer-attachment-list">
            {pendingAttachments.map((attachment) => (
              <Grid align="center" columns="implicit" gap="normal" className="chat-composer-attachment" key={attachment.id}>
                <Button
                  variant="row"
                  className={`chat-composer-attachment-preview${
                    attachment.previewUrl !== null ? " is-previewable" : ""
                  }`}
                  disabled={attachment.previewUrl === null}
                  onClick={() => setPreviewId(attachment.id)}
                >
                  {attachment.previewUrl !== null ? (
                    <img alt={attachment.name} src={attachment.previewUrl} />
                  ) : (
                    <Inline as="span" align="center" justify="center" className="chat-composer-attachment-icon" aria-hidden="true">
                      <File size={16} />
                    </Inline>
                  )}
                </Button>
                <Grid columns="single" gap="0" className="chat-composer-attachment-meta">
                  <AttachmentName className="perdura-text-loud perdura-text-label chat-composer-attachment-name" name={attachment.name} revealTruncated />
                  <Text role="metadata">
                    {formatByteSize(attachment.size)}
                  </Text>
                </Grid>
                <Button
                  aria-label={t("chat.channelChatSurface.removeAttachment", {
                    name: attachment.name,
                  })}
                  variant="row"
                  className="chat-composer-attachment-remove"
                  disabled={composer.sending}
                  onClick={() => removePendingAttachment(attachment.id)}
                >
                  <X size={12} weight="bold" />
                </Button>
              </Grid>
            ))}
          </Row>
        ) : null}
        {dropActive ? (
          <Inline align="center" gap="normal" className="perdura-text-label perdura-text-semibold task-chat-dropzone" aria-live="polite">
            <UploadSimple size={16} weight="bold" />
            <span>{t("chat.channelChatSurface.dropFilesToAttach")}</span>
          </Inline>
        ) : null}
        <ComposerControls className="task-chat-compose-row">
          <Cluster wrap="nowrap" gap="0" className="task-chat-composer-menu">
            <Button
              variant="row"
              className="task-chat-tool"
              disabled={!composer.canAttach || composer.disabled}
              onClick={() => setAttachmentMenuOpen((current) => !current)}
              ref={attachmentMenuAnchorRef}
              {...tooltip(t("chat.channelChatSurface.openComposerMenu"), "top")}
            >
              <Plus size={16} />
            </Button>
            <AnchoredPopover
              anchorRef={attachmentMenuAnchorRef}
              className="task-chat-composer-menu-popover"
              matchAnchorWidth={false}
              onDismiss={() => {
                setAttachmentMenuOpen(false);
                setDelegationFormOpen(false);
              }}
              open={attachmentMenuOpen || delegationFormOpen}
              role={delegationFormOpen ? undefined : "menu"}
            >
              {delegationFormOpen ? (
                <DelegationForm
                  disabled={composer.disabled}
                  draft={delegation}
                  onCancel={() => { setDelegationFormOpen(false); setDelegation(EMPTY_DELEGATION); }}
                  onChange={setDelegation}
                  onSubmit={(message) => { if (sendDelegationRequest(message)) setDelegation(EMPTY_DELEGATION); }}
                />
              ) : (
                  <>
                    <Button
                      disabled={!composer.canAttach || composer.disabled}
                      onClick={() => fileInputRef.current?.click()}
                      variant="option"
                    >
                      <Paperclip size={16} />
                      <span>{t("chat.channelChatSurface.addFromFile")}</span>
                    </Button>
                    <Button
                      disabled={composer.disabled || composer.target === null}
                      onClick={() => setDelegationFormOpen(true)}
                      variant="option"
                    >
                      <ListPlus size={16} />
                      <span>{t("chat.channelChatSurface.delegateWorkMenuItem")}</span>
                    </Button>
                  </>
                )}
              </AnchoredPopover>
            </Cluster>
          <textarea
            aria-label={labelledBy === undefined ? t("chat.channelChatSurface.messageField") : undefined}
            aria-labelledby={labelledBy}
            className="task-chat-textarea"
            disabled={composer.disabled}
            onChange={(event) => setDraft(event.currentTarget.value)}
            onKeyDown={(event) => {
              if (event.key !== "Enter" || event.shiftKey) {
                return;
              }
              if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) {
                // This Enter confirms an IME composition candidate (e.g. a pinyin
                // pick) rather than submitting the draft; Safari has already
                // cleared isComposing by this point, hence the keyCode 229
                // fallback. Leave the keydown alone so the IME owns it.
                return;
              }
              event.preventDefault();
              void handleSend();
            }}
            onPaste={handleTextareaPaste}
            ref={composerTextareaRef}
            rows={1}
            value={draft}
          />
          <Cluster wrap="nowrap" className="task-chat-tools">
            <Button
              variant="row"
              className="task-chat-send"
              disabled={
                composer.sending ||
                dispatching ||
                composer.disabled ||
                (draft.trim() === "" && pendingAttachments.length === 0)
              }
              onClick={() => void handleSend()}
              {...tooltip(t("chat.channelChatSurface.sendMessage"), "top")}
            >
              <ArrowUp size={16} weight="bold" />
            </Button>
          </Cluster>
        </ComposerControls>
        <FailureNote failure={composer.error} />
      </Grid>
      <AppDialog
        bodyClassName="task-chat-preview-dialog-body"
        kicker="dialog.attachment-preview"
        className="task-chat-preview-modal"
        onClose={() => setPreviewId(null)}
        open={previewAttachment !== null}
        title={previewAttachment?.name ?? t("chat.channelChatSurface.attachmentPreviewDefault")}
      >
        {previewAttachment !== null ? (
          <Row justify="center" className="task-chat-preview-dialog">
            <img
              alt={previewAttachment.name}
              className="task-chat-preview-image"
              src={previewAttachment.previewUrl ?? undefined}
            />
          </Row>
        ) : null}
      </AppDialog>
    </>
  );
}

/**
 * A structured way to write one readable request: the text it assembles is what
 * a person typing the request by hand would have written.
 */
function DelegationForm({ disabled, draft, onCancel, onChange, onSubmit }: {
  disabled: boolean;
  draft: typeof EMPTY_DELEGATION;
  onCancel: () => void;
  onChange: (draft: typeof EMPTY_DELEGATION) => void;
  onSubmit: (message: string) => void;
}) {
  const request = { args: draft.args.trim(), goal: draft.goal.trim() };
  return (
    <Grid columns="single" gap="normal" className="task-chat-delegation-form">
      <Grid as="label" columns="single" gap="tight" className="perdura-text-metadata task-chat-delegation-field">
        <span>{t("chat.channelChatSurface.delegateWorkGoalLabel")}</span>
        <textarea
          onChange={(event) => onChange({ ...draft, goal: event.target.value })}
          placeholder={t("chat.channelChatSurface.delegateWorkGoalPlaceholder")}
          rows={2}
          value={draft.goal}
        />
      </Grid>
      <Grid as="label" columns="single" gap="tight" className="perdura-text-metadata task-chat-delegation-field">
        <span>{t("chat.channelChatSurface.delegateWorkArgsLabel")}</span>
        <input
          onChange={(event) => onChange({ ...draft, args: event.target.value })}
          placeholder={t("chat.channelChatSurface.delegateWorkArgsPlaceholder")}
          type="text"
          value={draft.args}
        />
      </Grid>
      <Row gap="normal" className="task-chat-delegation-form-actions">
        <Button onClick={onCancel} variant="secondary">
          {t("chat.channelChatSurface.delegateWorkCancelButton")}
        </Button>
        <Button
          disabled={request.goal === "" || disabled}
          onClick={() => onSubmit(request.args === ""
            ? t("chat.channelChatSurface.delegationRequestTemplate", { goal: request.goal })
            : t("chat.channelChatSurface.delegationRequestWithArgsTemplate", request))}
          variant="primary"
        >
          {t("chat.channelChatSurface.delegateWorkSubmitButton")}
        </Button>
      </Row>
    </Grid>
  );
}
