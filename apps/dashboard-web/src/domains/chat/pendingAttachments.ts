export type ComposerPendingAttachment = {
  id: string;
  file: File;
  isPreviewOpen: boolean;
  isPreviewable: boolean;
  mimeType: string;
  name: string;
  previewUrl: string | null;
  size: number;
};

let nextAttachmentId = 0;

function createAttachmentId(): string {
  nextAttachmentId += 1;
  return `attachment-${nextAttachmentId}`;
}

function createPreviewUrl(file: File): string | null {
  if (!file.type.startsWith("image/")) {
    return null;
  }
  return URL.createObjectURL(file);
}

export function createPendingAttachments(
  files: readonly File[],
): ComposerPendingAttachment[] {
  return files.map((file) => ({
    id: createAttachmentId(),
    file,
    isPreviewOpen: false,
    isPreviewable: file.type.startsWith("image/"),
    mimeType: file.type,
    name: file.name,
    previewUrl: createPreviewUrl(file),
    size: file.size,
  }));
}

export function revokePendingAttachmentPreview(
  attachment: ComposerPendingAttachment,
): void {
  if (attachment.previewUrl === null) {
    return;
  }
  URL.revokeObjectURL(attachment.previewUrl);
}

export function revokePendingAttachmentPreviews(
  attachments: readonly ComposerPendingAttachment[],
): void {
  attachments.forEach(revokePendingAttachmentPreview);
}
