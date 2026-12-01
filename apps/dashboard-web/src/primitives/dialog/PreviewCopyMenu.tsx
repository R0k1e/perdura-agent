import { CopySimple, DotsThree } from "@phosphor-icons/react";
import { useEffect, useRef, useState } from "react";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";
import { hint } from "@/primitives/tooltip";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";

export function PreviewCopyMenu({ text, label, copiedLabel }: { text: string; label: string; copiedLabel?: string }) {
  const anchor = useRef<HTMLButtonElement>(null);
  const item = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const { copied, copy } = useCopyToClipboard();
  const more = t("primitives.appDialog.moreActions");
  useEffect(() => {
    if (!open) return;
    const frame = requestAnimationFrame(() => item.current?.focus());
    return () => cancelAnimationFrame(frame);
  }, [open]);
  const close = () => { setOpen(false); anchor.current?.focus(); };

  return <>
    <Button ref={anchor} variant="icon" aria-label={more} aria-haspopup="menu" aria-expanded={open} {...hint(copied && copiedLabel !== undefined ? copiedLabel : more)} onClick={() => setOpen(!open)} onKeyDown={event => {
      if (open && event.key === "Escape") { event.preventDefault(); close(); }
    }}>
      <DotsThree weight="bold" size={18} aria-hidden="true" />
    </Button>
    <AnchoredPopover open={open} anchorRef={anchor} onDismiss={close} matchAnchorWidth={false} placement="bottom-end" role="menu" aria-label={more}>
      <Button ref={item} variant="option" role="menuitem" onKeyDown={event => {
        if (event.key === "Tab") close();
      }} onClick={() => { copy(text); close(); }}>
        <CopySimple size={16} aria-hidden="true" />{label}
      </Button>
    </AnchoredPopover>
  </>;
}
