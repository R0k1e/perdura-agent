import { useCallback, useEffect, useRef, useState } from "react";

const ATTACHMENT_FILENAME = /filename="([^"]+)"/;

export type DownloadRequest = () => Promise<Response>;

function attachmentFilename(response: Response): string {
  const disposition = response.headers.get("content-disposition");
  const matched = disposition === null ? null : ATTACHMENT_FILENAME.exec(disposition);
  if (matched === null) {
    throw new Error(
      `useDownloadFile: the response declares no Content-Disposition filename, ` +
        `so the file cannot be named; url=${response.url || "(same document)"} ` +
        `status=${response.status} content-disposition=${disposition ?? "absent"}`,
    );
  }
  return matched[1];
}

export function saveBlob(blob: Blob, filename: string): void {
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = objectUrl;
  anchor.download = filename;
  anchor.rel = "noopener";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  // The click starts the transfer asynchronously, so the object URL stays
  // resolvable until the current task yields.
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
}

/**
 * The single file-download implementation. Callers render their own affordance,
 * pass a request that resolves to an attachment response, and read `downloading`
 * and `error` for the transient state. The saved name comes from canonical
 * resource metadata when supplied, otherwise the response's Content-Disposition.
 * An anchor plus an object URL needs no local-file
 * capability, so this works on every platform the dashboard runs on.
 */
export function useDownloadFile(): {
  download: (request: DownloadRequest, resourceFilename?: string) => Promise<void>;
  downloading: boolean;
  error: unknown;
} {
  const [downloading, setDownloading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const download = useCallback(async (request: DownloadRequest, resourceFilename?: string) => {
    setDownloading(true);
    setError(null);
    try {
      const response = await request();
      const filename = resourceFilename ?? attachmentFilename(response);
      saveBlob(await response.blob(), filename);
    } catch (cause) {
      if (mounted.current) {
        setError(cause);
      }
    } finally {
      if (mounted.current) {
        setDownloading(false);
      }
    }
  }, []);

  return { download, downloading, error };
}
