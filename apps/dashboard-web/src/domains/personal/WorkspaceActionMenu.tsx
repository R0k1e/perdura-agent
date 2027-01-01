import { useCallback, useRef, useState, type ReactNode } from "react";
import { DotsThree } from "@phosphor-icons/react";
import type { ContextTarget } from "@/app/contextTarget";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { WorkspaceActions } from "./WorkspaceActions";
import { nextTabIndex } from "@/primitives/tabs/keyboard";

export function WorkspaceActionMenu({ target, lifecycle, title, children, before, after }: { target: ContextTarget; lifecycle: string; title?: string | null; children?: ReactNode; before?: (close: () => void) => ReactNode; after?: (close: () => void) => ReactNode }) {
  const anchor = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLElement | null>(null);
  const [menu, setMenu] = useState<"unopened" | "open" | "closed">("unopened");
  const open = menu === "open";
  const openMenu = (element: HTMLElement) => {
    opener.current = element.closest<HTMLElement>("button, a, [tabindex]") ?? anchor.current;
    setMenu("open");
  };
  const focusMenu = useCallback((element: HTMLDivElement | null) => {
    if (element !== null) (element.querySelector<HTMLElement>('[role="menuitem"]:not(:disabled)') ?? element).focus();
  }, []);
  const closeAfterAction = () => {
    opener.current?.focus();
    setMenu("closed");
  };
  return <div
    ref={anchor}
    className={children === undefined ? "personal-work-card-menu" : undefined}
    onContextMenu={event => {
      if (!event.currentTarget.contains(event.target as Node)) return;
      event.preventDefault();
      openMenu(event.target as HTMLElement);
    }}
    onKeyDown={event => {
      if (!event.currentTarget.contains(event.target as Node)) return;
      if (event.key === "ContextMenu" || event.shiftKey && event.key === "F10") {
        event.preventDefault();
        openMenu(event.target as HTMLElement);
      }
    }}
  >
    {children ?? <Button variant="icon" aria-label={t("personal.workActions")} aria-haspopup="menu" aria-expanded={open} onClick={event => { if (open) setMenu("closed"); else openMenu(event.currentTarget); }}><DotsThree size={18} aria-hidden="true" /></Button>}
    {menu !== "unopened" && <WorkspaceActions target={target} title={title} lifecycle={lifecycle} shown={open} onAction={closeAfterAction} renderActions={actions =>
      <AnchoredPopover matchAnchorWidth={false} placement="bottom-end" className="workspace-directory-menu" open={open} anchorRef={anchor} onDismiss={() => setMenu("closed")} role="menu" aria-label={t("personal.workspaceActions")}>
        <div ref={focusMenu} tabIndex={-1} onKeyDown={event => {
          if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            closeAfterAction();
            return;
          }
          if (event.key === "Tab") {
            closeAfterAction();
            return;
          }
          const items = [...event.currentTarget.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)')];
          const current = items.indexOf(document.activeElement as HTMLElement);
          const next = nextTabIndex(event.key, current < 0 && event.key === "ArrowUp" ? 0 : current, items.length, "vertical");
          if (next !== null) {
            event.preventDefault();
            items[next]?.focus();
          }
        }}>{before?.(closeAfterAction)}{actions}{after?.(closeAfterAction)}</div>
      </AnchoredPopover>
    } />}
  </div>;
}
