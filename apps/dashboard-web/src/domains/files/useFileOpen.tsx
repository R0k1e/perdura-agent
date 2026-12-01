import { Grid, Text } from "@/primitives/StyleUtilities";
import { useCallback, useEffect, useRef, useState } from "react";
import type { ApiClient } from "@/infra/platform/apiClient";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { t } from "@/infra/i18n/t";
import { FileBlobContent } from "./FileBlobContent";
import { FileDownloadLink } from "./FileDownloadLink";

function fileTitle(name: string): string {
  return name.split("/").filter(Boolean).at(-1) ?? name;
}

/** Files, immutable results and conversation attachments share this opening path. */
export function useFileOpen(api: ApiClient | null, onOpenFile?: (path: string) => void) {
  const [preview, setPreview] = useState<{ name: string; blob: Blob | null; failure: unknown } | null>(null);
  const generation = useRef(0);
  const apiRoot = api?.rootUrl();
  useEffect(() => {
    setPreview(null);
    return () => { generation.current += 1; };
  }, [apiRoot]);
  const openFile = useCallback(async (url: string, name: string, onOpened?: () => void) => {
    if (api === null) return;
    const current = ++generation.current;
    setPreview({ name, blob: null, failure: null });
    try {
      const response = await api.fetch(url);
      const blob = await response.blob();
      if (current !== generation.current) return;
      onOpened?.();
      if (blob.type.startsWith("image/") || blob.type === "application/pdf" || blob.type.startsWith("text/") || /(?:json|xml|yaml)/.test(blob.type) || /\.(?:md|txt|csv|tsv|py|js|ts|tsx|jsx|json|jsonl|toml|yaml|yml|log|sh|css|html?|xml)$/i.test(name)) {
        setPreview({ name, blob, failure: null });
      } else {
        const objectUrl = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = objectUrl;
        link.download = name.split("/").at(-1) ?? name;
        link.click();
        setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
        setPreview(null);
      }
    } catch (failure: unknown) {
      if (current === generation.current) setPreview({ name, blob: null, failure });
    }
  }, [api]);
  const dialog = preview === null ? null : <AppDialog open peek title={fileTitle(preview.name)} heightTier="document" headerActions={preview.blob === null ? null : <FileDownloadLink blob={preview.blob} name={fileTitle(preview.name)} />} headerContent={<Grid columns="single" gap="tight" className="file-preview-identity"><h2>{fileTitle(preview.name)}</h2>{preview.name !== fileTitle(preview.name) ? <Text role="metadata" className="file-preview-path">{preview.name}</Text> : null}</Grid>} onClose={() => { generation.current += 1; setPreview(null); }}>
    {preview.failure !== null ? <FailureNote failure={preview.failure} /> : preview.blob === null ? <LoadingIndicator layout="block" label={t("files.content.loading")} /> : <FileBlobContent blob={preview.blob} path={preview.name} onOpenFile={onOpenFile} />}
  </AppDialog>;
  return { openFile, dialog };
}
