import { DownloadSimple } from "@phosphor-icons/react";
import { useEffect, useState } from "react";
import { t } from "@/infra/i18n/t";
import { hint } from "@/primitives/tooltip";

/** The download action of a file preview, kept in the dialog header beside the close control. */
export function FileDownloadLink({ blob, name }: { blob: Blob; name: string }) {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    const objectUrl = URL.createObjectURL(blob);
    setUrl(objectUrl);
    return () => URL.revokeObjectURL(objectUrl);
  }, [blob]);
  if (url === null) return null;
  return <a className="btn btn--icon" href={url} download={name} aria-label={t("personal.downloadFile")} {...hint(t("personal.downloadFile"))}><DownloadSimple aria-hidden="true" size={16} /></a>;
}
