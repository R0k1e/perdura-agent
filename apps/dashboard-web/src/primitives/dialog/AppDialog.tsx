import { Grid, Row } from "@/primitives/StyleUtilities";
import {
  useContext,
  useEffect,
  useId,
  useSyncExternalStore,
  useLayoutEffect,
  useRef,
  useState,
  type MouseEvent,
  type PropsWithChildren,
  type ReactNode,
  type RefObject,
} from "react";
import { ModalFocusBoundaryContext, useModalFocusBoundary } from "./useModalFocusBoundary";
import { createPortal } from "react-dom";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { hint } from "@/primitives/tooltip";
import { X } from "@phosphor-icons/react";
import { Select } from "@/primitives/Select";
import { PreviewConversationContext } from "./PreviewConversationContext";
import { DialogHeaderToolsContext } from "./DialogHeaderTools";
import { DOCUMENT_VIEWS, useDocumentView, type DocumentView } from "./documentView";

// The dialog's height budget. A dialog states which shape its content is —
// there is no default, so every caller declares one rather than inheriting a
// shared guess. "confirm" is content-driven up to a small cap (a sentence and
// two buttons); "form" is a fixed working height fields don't usually
// outgrow; "document" is the tallest tier, for prose or logs a reader scrolls
// inside deliberately.
export type AppDialogHeightTier = "confirm" | "form" | "document";

const BACKDROP_CLASS: Readonly<Record<Exclude<DocumentView, "side">, string>> = { centred: "modal-backdrop modal-backdrop--centred", full: "modal-backdrop modal-backdrop--full" };
const SURFACE_CLASS: Readonly<Record<DocumentView, string>> = { side: "modal-surface--peek modal-surface--side", centred: "modal-surface--peek modal-surface--centred", full: "modal-surface--peek modal-surface--full" };

const PHONE_QUERY = "(max-width: 700px)";
const REDUCED_MOTION = "(prefers-reduced-motion: reduce)";

function subscribePhone(onChange: () => void) {
  const query = window.matchMedia?.(PHONE_QUERY);
  query?.addEventListener("change", onChange);
  return () => query?.removeEventListener("change", onChange);
}

function viewLabel(view: DocumentView): string {
  return view === "side" ? t("primitives.appDialog.viewSide") : view === "centred" ? t("primitives.appDialog.viewCentred") : t("primitives.appDialog.viewFull");
}

export function AppDialog({
  children,
  bodyClassName,
  className,
  heightTier,
  initialFocusRef,
  peek = false,
  returnFocusRef,
  open,
  onClose,
  title,
  headerContent,
  kicker,
  actions = null,
  headerActions = null,
  // A dialog whose `actions` already carry a dismiss-equivalent control (a
  // Cancel, a Close, a Done that both acknowledges and leaves) does not also
  // need the header's own `×` — the two would do the same thing. Defaults to
  // shown, because a dialog with no dismiss action in its footer (pure
  // informational content, or content-only actions like "Save") still needs
  // exactly one way to leave without committing anything.
  showHeaderClose = true,
}: PropsWithChildren<{
  bodyClassName?: string;
  className?: string;
  heightTier?: AppDialogHeightTier;
  initialFocusRef?: RefObject<HTMLElement | null>;
  // A document preview: every control lives in the header, and the person chooses a side panel,
  // a centred dialog or the full page. The choice is remembered across previews.
  peek?: boolean;
  returnFocusRef?: RefObject<HTMLElement | null>;
  open: boolean;
  onClose: () => void;
  title: string;
  headerContent?: ReactNode;
  kicker?: string;
  actions?: ReactNode;
  // Controls that belong to the dialog's head, beside the close control, so one action does
  // not reserve a whole footer bar.
  headerActions?: ReactNode;
  showHeaderClose?: boolean;
}>) {
  const closeRef = useRef<HTMLButtonElement>(null);
  const surfaceRef = useRef<HTMLElement | null>(null);
  const titleId = useId();
  const [view, chooseView] = useDocumentView();
  const [toolsSlot, setToolsSlot] = useState<HTMLElement | null>(null);
  const phone = useSyncExternalStore(subscribePhone, () => window.matchMedia?.(PHONE_QUERY).matches ?? false, () => false);
  const [dock, setDock] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => {
    const slot = document.getElementById("workspace-preview-slot");
    if (slot !== dock) setDock(slot);
  }, [dock]);
  const parentBoundary = useContext(ModalFocusBoundaryContext);
  const sidePanel = peek && view === "side" && !phone && dock !== null && parentBoundary === null;
  const modalView = view === "side" ? "centred" : view;
  const exit = useRef<Animation | null>(null);
  useEffect(() => () => {
    exit.current?.cancel();
    exit.current = null;
  }, [open, sidePanel]);

  function leave(next: () => void) {
    if (exit.current !== null) return;
    const surface = surfaceRef.current;
    if (!sidePanel || !surface?.animate || window.matchMedia(REDUCED_MOTION).matches) {
      next();
      return;
    }
    const animation = surface.animate([{ translate: "0" }, { translate: "calc(100% + var(--preview-aside-gutter))" }], {
      duration: 180, easing: "ease-in", fill: "forwards",
    });
    exit.current = animation;
    void animation.finished.then(() => { animation.cancel(); exit.current = null; next(); }, () => undefined);
  }

  const dismiss = () => leave(onClose);
  const openConversation = useContext(PreviewConversationContext);
  const closeLabel = t(sidePanel && openConversation !== null ? "primitives.appDialog.closeSidePreview" : "primitives.appDialog.closeButton");
  const closeFromHeader = () => leave(() => {
    onClose();
    if (sidePanel) openConversation?.();
  });
  const [dialogLayer, setDialogLayer] = useState<HTMLElement | null>(() => typeof document === "undefined" ? null : document.getElementById("dialog-layer-root"));
  useLayoutEffect(() => {
    const mountedLayer = document.getElementById("dialog-layer-root");
    if (mountedLayer !== dialogLayer) setDialogLayer(mountedLayer);
  });

  const boundary = useModalFocusBoundary({
    open, surfaceRef, initialFocusRef: initialFocusRef ?? (showHeaderClose ? closeRef : undefined), returnFocusRef, host: sidePanel ? dock : dialogLayer, onClose: dismiss, modal: !sidePanel,
    getBackgroundElements: (surface) => {
      const backdrop = surface.parentElement;
      const layer = backdrop?.parentElement;
      if (layer === null || layer === undefined || dialogLayer === null) return [];
      return [...Array.from(dialogLayer.parentElement?.children ?? []).filter((element): element is HTMLElement => element instanceof HTMLElement && element !== dialogLayer && element.id !== "popover-layer-root"), ...Array.from(layer.children).filter((element): element is HTMLElement => element instanceof HTMLElement && element !== backdrop)];
    },
  });

  if (!open) {
    return null;
  }

  function closeOnBackdropClick(event: MouseEvent<HTMLDivElement>) {
    // Only the backdrop itself (not a bubbled click from the dialog surface) dismisses.
    if (event.target === event.currentTarget) {
      dismiss();
    }
  }

  const surface = (
      <Grid as="section" columns="implicit" gap="loose"
        aria-labelledby={headerContent === undefined ? titleId : undefined}
        aria-label={headerContent === undefined ? undefined : title}
        aria-modal={sidePanel ? "false" : "true"}
        className={[
          "modal-surface",
          heightTier ? `modal-surface--${heightTier}` : null,
          peek ? SURFACE_CLASS[sidePanel ? "side" : modalView] : null,
          className,
        ]
          .filter((part): part is string => part !== null && part !== undefined)
          .join(" ")}
        ref={surfaceRef}
        role="dialog"
        tabIndex={-1}
      >
        <ModalFocusBoundaryContext.Provider value={boundary}>
        <DialogHeaderToolsContext.Provider value={peek ? toolsSlot : null}>
        <Grid as="header" columns="implicit" gap="loose" className="dialog-head">
          {headerContent ?? <div>
            {kicker ? <span className="kicker">{kicker}</span> : null}
            <h2 id={titleId}>{title}</h2>
          </div>}
          {headerActions === null && !showHeaderClose && !peek ? null : <Row align="center" gap="tight" justify="end" className="dialog-head-controls">
            {/* The close control comes first in focus order, so opening a dialog never lands on an action. */}
            {showHeaderClose ? (
              <Button ref={closeRef} aria-label={closeLabel} onClick={closeFromHeader} variant="icon" {...hint(closeLabel)}>
                <X size={16} aria-hidden="true" />
              </Button>
            ) : null}
            {peek ? <div className="dialog-head-tools" ref={setToolsSlot} /> : null}
            {headerActions === null ? null : <div className="dialog-head-actions">{headerActions}</div>}
            {peek ? <div className="dialog-view-switch">
              <Select ariaLabel={t("primitives.appDialog.currentView", { view: viewLabel(view) })}
                triggerHint={{ text: t("primitives.appDialog.viewGroup"), side: "top" }} matchAnchorWidth={false}
                value={view} options={DOCUMENT_VIEWS.map(choice => ({ value: choice, label: viewLabel(choice) }))}
                placeholder={viewLabel(view)} emptyOptionsMessage={t("primitives.appDialog.viewGroup")}
                onChange={choice => { if (choice !== view) leave(() => chooseView(choice)); }} />
            </div> : null}
          </Row>}
        </Grid>
        <Grid columns="implicit" gap="normal" className={bodyClassName ? `dialog-body ${bodyClassName}` : "dialog-body"}>
          {children}
        </Grid>
        {actions ? <Row as="footer" gap="normal" justify="end" wrap="wrap" className="dialog-actions">{actions}</Row> : null}
        </DialogHeaderToolsContext.Provider>
        </ModalFocusBoundaryContext.Provider>
      </Grid>
  );

  if (sidePanel) return createPortal(surface, dock);
  const dialogNode = <Grid columns="implicit" className={peek ? BACKDROP_CLASS[modalView] : "modal-backdrop"} onClick={closeOnBackdropClick} role="presentation">{surface}</Grid>;
  return dialogLayer === null ? dialogNode : createPortal(dialogNode, dialogLayer);
}
