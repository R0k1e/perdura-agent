import { Grid, Inline } from "@/primitives/StyleUtilities";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { FileTextContent } from "./FileTextContent";
import { htmlPreviewDocument } from "./htmlPreviewDocument";
import { DialogHeaderTool } from "@/primitives/dialog/DialogHeaderTools";
import { useModalFrameEvents } from "@/primitives/dialog/useModalFrameEvents";

function fileName(path: string): string {
  return path.split("/").filter(Boolean).at(-1) ?? path;
}

export function FileBlobContent({ blob, path, onOpenFile }: { blob: Blob; path: string; onOpenFile?: (path: string) => void }) {
  const [display, setDisplay] = useState<{ source: Blob; url: string; text: string | null; error: unknown } | null>(null);
  const [sourceView, setSourceView] = useState(false);
  const frame = useRef<HTMLIFrameElement>(null);
  const [unsupportedLink, setUnsupportedLink] = useState(false);
  const reportUnsupportedLink = useCallback(() => setUnsupportedLink(true), []);
  useModalFrameEvents(frame, "null", reportUnsupportedLink);
  const name = fileName(path);
  const image = blob.type.startsWith("image/");
  const html = !image && (blob.type.split(";")[0] === "text/html" || /\.html?$/i.test(path));
  const markdown = name.toLowerCase().endsWith(".md") || blob.type.split(";")[0] === "text/markdown";
  const svg = blob.type.split(";")[0] === "image/svg+xml";
  const htmlDocument = useMemo(() => html && display?.text != null ? htmlPreviewDocument(display.text) : null, [html, display?.text]);
  const textual = svg || (!image && (blob.type.startsWith("text/") || /(?:json|javascript|xml|yaml)/.test(blob.type) || /\.(?:md|txt|csv|tsv|py|js|ts|tsx|jsx|json|jsonl|toml|yaml|yml|log|sh|css|html?|xml)$/i.test(path)));
  useEffect(() => {
    const objectUrl = URL.createObjectURL(blob);
    setDisplay({ source: blob, url: objectUrl, text: null, error: null });
    setUnsupportedLink(false);
    setSourceView(false);
    let active = true;
    if (textual) {
      void blob.text().then((value) => { if (active) setDisplay({ source: blob, url: objectUrl, text: value, error: null }); }, (error: unknown) => { if (active) setDisplay({ source: blob, url: objectUrl, text: null, error }); });
    }
    return () => { active = false; URL.revokeObjectURL(objectUrl); };
  }, [blob, textual]);
  if (display?.source !== blob) return <LoadingIndicator layout="block" label={t("files.content.loading")} />;
  if (display.error !== null) return <FailureNote context={t("files.content.loadError")} failure={display.error} />;
  let preview;
  if (html) preview = htmlDocument === null ? <LoadingIndicator layout="block" label={t("files.content.loading")} /> : <iframe key={display.url} ref={frame} className="files-document-pdf" title={path} sandbox="allow-scripts allow-downloads" srcDoc={htmlDocument} />;
  else if (image && (!svg || !sourceView)) preview = <img className="files-document-image" src={display.url} alt={path} />;
  else if (textual) preview = display.text === null ? <LoadingIndicator layout="block" label={t("files.content.loading")} /> : <FileTextContent path={path} name={name} mediaType={blob.type} text={display.text} onOpenFile={onOpenFile} sourceView={markdown && sourceView} />;
  else if (blob.type === "application/pdf") preview = <iframe className="files-document-pdf" src={display.url} title={path} sandbox="" />;
  const showModes = (svg || (!image && markdown)) && display.text !== null;
  return <Grid columns="single" className="file-preview">
    {showModes ? <DialogHeaderTool>
      <Inline gap="tight" className="file-preview-mode" role="group" aria-label={t("files.content.reading")}>
        <Button size="sm" variant="chip" aria-pressed={!sourceView} onClick={() => setSourceView(false)}>{t("primitives.markdownBlock.viewRenderedButton")}</Button>
        <Button size="sm" variant="chip" aria-pressed={sourceView} onClick={() => setSourceView(true)}>{t("primitives.markdownBlock.viewSourceButton")}</Button>
      </Inline>
    </DialogHeaderTool> : null}
    {unsupportedLink ? <p role="status">{t("files.content.linkUnavailable")}</p> : null}
    <div className="file-preview-document">{preview}</div>
  </Grid>;
}
