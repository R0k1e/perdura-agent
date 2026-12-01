import { CopySimple, DownloadSimple, Export, ImageSquare, ShareNetwork } from "@phosphor-icons/react";
import { useEffect, useRef, useState } from "react";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";
import { hint } from "@/primitives/tooltip";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { saveBlob } from "@/primitives/useDownloadFile";
import { renderReceiptImage } from "./receiptImage";
import { receiptLines, receiptText, type Receipt } from "./receiptModel";

type Notice = "copied" | "failed" | null;

/** The one Share control of a receipt: the image or the text of exactly what it shows, or the system share sheet. */
export function ReceiptShare({ receipt }: { receipt: Receipt }) {
  const anchor = useRef<HTMLButtonElement>(null);
  const first = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [notice, setNotice] = useState<Notice>(null);
  const text = useCopyToClipboard();
  const canShare = typeof navigator.share === "function";
  useEffect(() => {
    if (!open) return;
    const frame = requestAnimationFrame(() => first.current?.focus());
    return () => cancelAnimationFrame(frame);
  }, [open]);
  useEffect(() => { if (text.copied) setNotice("copied"); else if (text.failed) setNotice("failed"); }, [text.copied, text.failed]);
  const close = () => { setOpen(false); anchor.current?.focus(); };
  const image = () => renderReceiptImage(receiptLines(receipt));
  const run = (action: () => Promise<void>) => () => {
    close();
    setNotice(null);
    action().then(() => setNotice("copied"), () => setNotice("failed"));
  };
  const fileName = `${receipt.workspace.replace(/[^\p{L}\p{N}]+/gu, "-").replace(/^-|-$/g, "") || "receipt"}-receipt.png`;
  return <div className="receipt-share">
    <Button ref={anchor} variant="icon" aria-label={t("personal.receipt.share.label")} {...hint(t("personal.receipt.share.label"))} aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(!open)} onKeyDown={event => { if (open && event.key === "Escape") { event.preventDefault(); close(); } }}>
      <Export size={16} aria-hidden="true" />
    </Button>
    <AnchoredPopover open={open} anchorRef={anchor} onDismiss={close} matchAnchorWidth={false} placement="bottom-end" role="menu" aria-label={t("personal.receipt.share.label")}>
      <Button ref={first} variant="option" role="menuitem" onClick={run(async () => {
        const blob = await image();
        await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
      })}><ImageSquare size={16} aria-hidden="true" />{t("personal.receipt.share.copyImage")}</Button>
      <Button variant="option" role="menuitem" onClick={run(async () => saveBlob(await image(), fileName))}><DownloadSimple size={16} aria-hidden="true" />{t("personal.receipt.share.saveImage")}</Button>
      <Button variant="option" role="menuitem" onClick={() => { close(); setNotice(null); text.copy(receiptText(receipt)); }}><CopySimple size={16} aria-hidden="true" />{t("personal.receipt.share.copyText")}</Button>
      {canShare ? <Button variant="option" role="menuitem" onClick={run(async () => {
        const file = new File([await image()], fileName, { type: "image/png" });
        const files = navigator.canShare?.({ files: [file] }) === true ? [file] : undefined;
        await navigator.share({ title: `${t("personal.receipt.name")} · ${receipt.workspace}`, text: receiptText(receipt), ...(files === undefined ? {} : { files }) });
        setNotice(null);
      })}><ShareNetwork size={16} aria-hidden="true" />{t("personal.receipt.share.system")}</Button> : null}
    </AnchoredPopover>
    <span role="status" className="receipt-share-notice">{notice === null ? "" : t(notice === "copied" ? "personal.receipt.share.copied" : "personal.receipt.share.failed")}</span>
  </div>;
}
