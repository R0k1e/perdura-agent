import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type SetStateAction,
  type ClipboardEvent,
  type DragEvent,
  type RefObject,
} from "react";
import {
  createPendingAttachments,
  revokePendingAttachmentPreview,
  revokePendingAttachmentPreviews,
  type ComposerPendingAttachment,
} from "./pendingAttachments";
import {
  type ChannelComposerModel,
  type ChannelSendSnapshot,
} from "./channelComposerModel";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import type { ReplyQuoteView } from "./ReplyQuote";
import { readComposerDraft, writeComposerDraft } from "./composerDrafts";
import { t } from "@/infra/i18n/t";

export function useChannelComposer({
  composer,
  events,
  onSelectReplyAnchor,
  replyAnchor,
  resetKey,
  scrollToBottom,
  viewportRef,
}: {
  composer: ChannelComposerModel;
  events: readonly ChannelChatEventViewModel[];
  onSelectReplyAnchor?: (anchor: ReplyQuoteView | null) => void;
  replyAnchor: ReplyQuoteView | null;
  resetKey: string;
  scrollToBottom: () => void;
  viewportRef: RefObject<HTMLDivElement | null>;
}) {
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const attachmentMenuAnchorRef = useRef<HTMLButtonElement | null>(null);
  const composerTextareaRef = useRef<HTMLTextAreaElement | null>(null);
  const pendingAttachmentsRef = useRef<ComposerPendingAttachment[]>([]);
  const [draft, setDraftState] = useState(() => readComposerDraft(composer.draftScope));
  const previousDraftScopeRef = useRef(composer.draftScope);
  // Every edit is kept for the conversation it was written in.
  const setDraft = useCallback((next: SetStateAction<string>) => {
    setDraftState((current) => {
      const value = typeof next === "function" ? next(current) : next;
      writeComposerDraft(previousDraftScopeRef.current, value);
      return value;
    });
  }, []);
  const previousResetKeyRef = useRef(resetKey);
  const sendOwnerRef = useRef({ key: resetKey, lifetime: {} });
  if (sendOwnerRef.current.key !== resetKey) sendOwnerRef.current = { key: resetKey, lifetime: {} };
  const [attachmentMenuOpen, setAttachmentMenuOpen] = useState(false);
  // The composer's "+" menu also opens a structured request form, not a
  // second Task-creation authority: submitting it assembles one readable
  // message and sends it through the exact same path a hand-typed request
  // would take, so the assistant remains the only thing that ever spawns a
  // Task (docs/architecture/context-lifecycle-and-data-plane.md — the default
  // Job assistant "is the sole owner of its orchestration").
  const [delegationFormOpen, setDelegationFormOpen] = useState(false);
  const [delegationGoal, setDelegationGoal] = useState("");
  const [delegationArgs, setDelegationArgs] = useState("");
  const [dragDepth, setDragDepth] = useState(0);
  const [pendingAttachments, setPendingAttachments] = useState<ComposerPendingAttachment[]>([]);
  const [dispatching, setDispatching] = useState(false);
  const [confirmedMessageId, setConfirmedMessageId] = useState<string | null>(null);
  useEffect(() => {
    if (confirmedMessageId !== null && events.some((event) => event.messageId === confirmedMessageId)) setConfirmedMessageId(null);
  }, [events, confirmedMessageId]);
  // A failed send retains its exact intent for retry.
  const [failedSend, setFailedSend] = useState<ChannelSendSnapshot | null>(null);
  const failedSendRef = useRef(failedSend);
  failedSendRef.current = failedSend;
  const dropActive = dragDepth > 0;
  const previewAttachment =
    pendingAttachments.find(
      (attachment) => attachment.isPreviewOpen && attachment.previewUrl !== null,
    ) ?? null;

  useEffect(() => {
    pendingAttachmentsRef.current = pendingAttachments;
  }, [pendingAttachments]);

  useEffect(() => {
    if (previousDraftScopeRef.current !== composer.draftScope) {
      previousDraftScopeRef.current = composer.draftScope;
      setDraftState(readComposerDraft(composer.draftScope));
    }
  }, [composer.draftScope]);

  useEffect(
    () => {
      const viewport = viewportRef.current;
      return () => {
        queueMicrotask(() => {
          // Activity disconnects effects while retaining the connected reader DOM.
          if (viewport?.isConnected) return;
          sendOwnerRef.current = { key: sendOwnerRef.current.key, lifetime: {} };
          revokePendingAttachmentPreviews(pendingAttachmentsRef.current);
          revokePendingAttachmentPreviews(failedSendRef.current?.attachments ?? []);
        });
      };
    },
    [],
  );

  function clearPendingAttachments() {
    revokePendingAttachmentPreviews(pendingAttachmentsRef.current);
    pendingAttachmentsRef.current = [];
    setPendingAttachments([]);
  }

  // What the send takes from the composer. The reply parent is part of it: it
  // was frozen into the snapshot.
  function clearVisibleComposerState() {
    setDraft("");
    onSelectReplyAnchor?.(null);
    pendingAttachmentsRef.current = [];
    setPendingAttachments([]);
  }

  function queueFiles(files: readonly File[]) {
    if (!composer.canAttach || composer.disabled || files.length === 0) {
      return;
    }
    setPendingAttachments((current) => [...current, ...createPendingAttachments(files)]);
    setAttachmentMenuOpen(false);
  }

  function removePendingAttachment(attachmentId: string) {
    setPendingAttachments((current) => {
      const nextAttachments = current.filter((attachment) => attachment.id !== attachmentId);
      const removedAttachment = current.find((attachment) => attachment.id === attachmentId);
      if (removedAttachment !== undefined) {
        revokePendingAttachmentPreview(removedAttachment);
      }
      pendingAttachmentsRef.current = nextAttachments;
      return nextAttachments;
    });
  }

  function openAttachmentPreview(attachmentId: string) {
    setPendingAttachments((current) =>
      current.map((attachment) => ({
        ...attachment,
        isPreviewOpen: attachment.id === attachmentId,
      })),
    );
  }

  function closeAttachmentPreview(attachmentId: string) {
    setPendingAttachments((current) =>
      current.map((attachment) =>
        attachment.id === attachmentId
          ? { ...attachment, isPreviewOpen: false }
          : attachment,
      ),
    );
  }

  function handleFilesSelected(files: FileList | null) {
    if (files === null) {
      return;
    }
    queueFiles(Array.from(files));
  }

  async function handleAttachmentChange(event: ChangeEvent<HTMLInputElement>) {
    try {
      handleFilesSelected(event.currentTarget.files);
    } finally {
      event.currentTarget.value = "";
    }
  }

  function handleTextareaPaste(event: ClipboardEvent<HTMLTextAreaElement>) {
    const clipboardItems = Array.from(event.clipboardData.items);
    const files = clipboardItems
      .filter((item) => item.kind === "file")
      .map((item) => item.getAsFile())
      .filter((file): file is File => file !== null);
    if (files.length === 0) {
      return;
    }
    event.preventDefault();
    queueFiles(files);
  }

  function dragContainsFiles(event: DragEvent<HTMLElement>): boolean {
    return Array.from(event.dataTransfer.types).includes("Files");
  }

  function handleDragEnter(event: DragEvent<HTMLDivElement>) {
    if (!dragContainsFiles(event)) {
      return;
    }
    event.preventDefault();
    setDragDepth((current) => current + 1);
  }

  function handleDragOver(event: DragEvent<HTMLDivElement>) {
    if (!dragContainsFiles(event)) {
      return;
    }
    event.preventDefault();
    if (event.dataTransfer.dropEffect !== "copy") {
      event.dataTransfer.dropEffect = "copy";
    }
  }

  function handleDragLeave(event: DragEvent<HTMLDivElement>) {
    if (!dragContainsFiles(event)) {
      return;
    }
    event.preventDefault();
    setDragDepth((current) => (current <= 1 ? 0 : current - 1));
  }

  function handleDrop(event: DragEvent<HTMLDivElement>) {
    if (!dragContainsFiles(event)) {
      return;
    }
    event.preventDefault();
    setDragDepth(0);
    handleFilesSelected(event.dataTransfer.files);
  }

  async function dispatchSend(snapshot: ChannelSendSnapshot): Promise<void> {
    const owner = sendOwnerRef.current.lifetime;
    const belongsToOwner = () => owner === sendOwnerRef.current.lifetime;
    setDispatching(true);
    setFailedSend(null);
    try {
      const receipt = await composer.onSend(snapshot);
      if (receipt !== undefined && belongsToOwner()) setConfirmedMessageId(receipt.message_id);
      revokePendingAttachmentPreviews(snapshot.attachments);
    } catch (submitError) {
      if (belongsToOwner()) setFailedSend(snapshot);
      else revokePendingAttachmentPreviews(snapshot.attachments);
      throw submitError;
    } finally {
      if (belongsToOwner()) setDispatching(false);
    }
  }

  async function handleSend() {
    const trimmedDraft = draft.trim();
    if (composer.disabled || composer.sending || dispatching) {
      return;
    }
    if (trimmedDraft === "" && pendingAttachments.length === 0) {
      return;
    }
    if (composer.target === null) {
      return;
    }
    const snapshot: ChannelSendSnapshot = {
      attachments: [...pendingAttachments],
      message: draft,
      replyAnchor,
      target: composer.target,
    };
    clearVisibleComposerState();
    // The reader's own send is the one thing allowed to move a reader who had
    // scrolled away, because they are the one who asked for it. Everything else
    // reaching the flow follows only when they were already at its foot.
    scrollToBottom();
    void dispatchSend(snapshot).catch(() => undefined);
  }

  // A structured request over the same send path `handleSend` above uses —
  // not a second way to reach the assistant, a more structured way to fill
  // the first one. The assembled text is real, readable copy: what a reader
  // typing the request by hand would have written.
  function assembleDelegationRequestMessage(): string {
    const goal = delegationGoal.trim();
    const args = delegationArgs.trim();
    return args === ""
      ? t("chat.channelChatSurface.delegationRequestTemplate", { goal })
      : t("chat.channelChatSurface.delegationRequestWithArgsTemplate", { args, goal });
  }

  function handleSubmitDelegationForm() {
    if (composer.disabled || composer.sending || dispatching) {
      return;
    }
    if (delegationGoal.trim() === "") {
      return;
    }
    if (composer.target === null) {
      return;
    }
    const snapshot: ChannelSendSnapshot = {
      attachments: [],
      message: assembleDelegationRequestMessage(),
      replyAnchor: null,
      target: composer.target,
    };
    void dispatchSend(snapshot).catch(() => undefined);
    setDelegationFormOpen(false);
    setDelegationGoal("");
    setDelegationArgs("");
  }

  useEffect(() => {
    if (previousResetKeyRef.current === resetKey) return;
    previousResetKeyRef.current = resetKey;
    revokePendingAttachmentPreviews(failedSendRef.current?.attachments ?? []);
    setDispatching(false);
    setConfirmedMessageId(null);
    // A failed send belongs to the conversation it was written in — switching
    // Task or channel must drop it here too.
    setFailedSend(null);
    setAttachmentMenuOpen(false);
    setDragDepth(0);
    clearPendingAttachments();
    onSelectReplyAnchor?.(null);
  }, [resetKey]);

  return {
    attachmentMenuAnchorRef,
    attachmentMenuOpen,
    closeAttachmentPreview,
    composerTextareaRef,
    confirmedMessageId,
    delegationArgs,
    delegationFormOpen,
    delegationGoal,
    dispatching,
    dispatchSend,
    failedSend,
    draft,
    dropActive,
    fileInputRef,
    handleAttachmentChange,
    handleDragEnter,
    handleDragLeave,
    handleDragOver,
    handleDrop,
    handleSend,
    handleSubmitDelegationForm,
    handleTextareaPaste,
    openAttachmentPreview,
    pendingAttachments,
    previewAttachment,
    removePendingAttachment,
    setAttachmentMenuOpen,
    setDelegationArgs,
    setDelegationFormOpen,
    setDelegationGoal,
    setDraft,
  };
}

export type ChannelComposerController = ReturnType<typeof useChannelComposer>;
