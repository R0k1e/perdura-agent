import { Grid } from "@/primitives/StyleUtilities";
import { useEffect, useState } from "react";
import { File } from "@phosphor-icons/react";
import type { ChannelAttachmentViewModel } from "./channelChatViewModel";
import type { ApiClient } from "@/infra/platform/apiClient";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { useFileOpen } from "@/domains/files/useFileOpen";
import { AttachmentName } from "@/primitives/DashboardLayout";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { t } from "@/infra/i18n/t";

export function ChannelAttachment({ api, attachment }: { api: ApiClient; attachment: ChannelAttachmentViewModel }) {
  const [preview, setPreview] = useState<{ source: string; url: string } | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const { openFile, dialog } = useFileOpen(api);
  useEffect(() => {
    if (attachment.kind !== "image") return;
    const controller = new AbortController();
    let objectUrl: string | null = null;
    setFailure(null);
    void api.fetch(new URL(attachment.url), { signal: controller.signal }).then((response) => response.blob()).then((blob) => {
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(blob);
      setPreview({ source: attachment.url, url: objectUrl });
    }).catch((error: unknown) => { if (!controller.signal.aborted) setFailure(error); });
    return () => { controller.abort(); if (objectUrl !== null) URL.revokeObjectURL(objectUrl); };
  }, [api, attachment.kind, attachment.url]);
  const previewUrl = preview?.source === attachment.url ? preview.url : null;
  const open = () => { void openFile(attachment.url, attachment.name); };
  // An attachment is its own object beside the Message text, as wide as what it shows.
  return <Grid columns="implicit" gap="tight" className={attachment.kind === "image" ? "chat-attachment-tile" : "chat-attachment-file"}>
    {attachment.kind === "image" ? <>
      {previewUrl === null && failure === null ? <LoadingIndicator label={t("files.content.loading")} /> : null}
      <Grid as={Button} columns="implicit" gap="tight" variant="row" className="chat-attachment-tile-open" onClick={open}>
        {previewUrl === null ? null : <Grid as="span" columns="single" gap="0" className="chat-attachment-frame"><img alt={attachment.name} className="chat-attachment-image" onLoad={(loadEvent) => { if (loadEvent.currentTarget.getBoundingClientRect().width === 0) loadEvent.currentTarget.dataset.intrinsicSize = "none"; }} src={previewUrl} /></Grid>}
        <AttachmentName className="perdura-text-loud perdura-text-label chat-attachment-caption" name={attachment.name} />
      </Grid>
    </> : <Button variant="row" className="chat-attachment-file-open" onClick={open}>
      <Grid as="span" columns="single" gap="0" aria-hidden="true" className="chat-attachment-file-icon"><File size={16} /></Grid>
      <AttachmentName className="chat-attachment-file-name" name={attachment.name} />
      <small>{attachment.meta}</small>
    </Button>}
    <FailureNote failure={failure} />{dialog}
  </Grid>;
}
