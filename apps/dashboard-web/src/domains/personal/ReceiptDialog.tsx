import { X } from "@phosphor-icons/react";
import { useEffect, useLayoutEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { ProductPage } from "@/shell/ProductPage";
import { t } from "@/infra/i18n/t";
import type { ApiClient } from "@/infra/platform/apiClient";
import { Button } from "@/primitives/Button";
import { ModalFocusBoundaryContext, useModalFocusBoundary } from "@/primitives/dialog/useModalFocusBoundary";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { hint } from "@/primitives/tooltip";
import { latestReceiptResults } from "./receiptModel";
import { PendingDecision } from "./PendingDecision";
import { ReceiptView } from "./ReceiptView";
import type { ReceiptTarget } from "./receiptStore";
import { useMarkSeen } from "./useMarkSeen";
import { useReceipt } from "./useReceipt";
import { useReceiptsActivityLink } from "./ActivityPath";
import { activityIdentity } from "./activityLine";
import { activityLink, receiptActivityFocus } from "./activityNavigation";

type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;

/** The scrim shows only the paper: it scrolls when the paper is taller than the window, closes on Esc and on a click beside the paper, and keeps focus inside. */
function ReceiptSheet({ onClose, children }: { onClose: () => void; children: (close: ReactNode) => ReactNode }) {
  const surfaceRef = useRef<HTMLElement | null>(null);
  const [layer, setLayer] = useState<HTMLElement | null>(() => typeof document === "undefined" ? null : document.getElementById("dialog-layer-root"));
  useLayoutEffect(() => {
    const mounted = document.getElementById("dialog-layer-root");
    if (mounted !== layer) setLayer(mounted);
  });
  const boundary = useModalFocusBoundary({
    open: true, surfaceRef, initialFocusRef: surfaceRef, host: layer, onClose,
    getBackgroundElements: (surface) => {
      const scrim = surface.parentElement;
      if (layer === null || scrim === null) return [];
      return [...Array.from(layer.parentElement?.children ?? []).filter((element): element is HTMLElement => element instanceof HTMLElement && element !== layer && element.id !== "popover-layer-root")];
    },
  });
  const closeOnScrim = (event: MouseEvent<HTMLDivElement>) => { if (event.target === event.currentTarget) onClose(); };
  const node = <div className="receipt-scrim" role="presentation" onClick={closeOnScrim}>
    <section ref={surfaceRef} className="receipt-sheet" role="dialog" aria-modal="true" aria-label={t("personal.receipt.name")} tabIndex={-1}>
      <ModalFocusBoundaryContext.Provider value={boundary}>
        {children(<Button variant="icon" className="receipt-close" aria-label={t("personal.receipt.close")} {...hint(t("personal.receipt.close"))} onClick={onClose}><X size={14} aria-hidden="true" /></Button>)}
      </ModalFocusBoundaryContext.Provider>
    </section>
  </div>;
  return layer === null ? node : createPortal(node, layer);
}

/** The receipt of one Work item. */
export function ReceiptDialog({ api, target, onClose, onNavigate }: { api: ApiClient | null; target: ReceiptTarget; onClose: () => void; onNavigate: Navigate }) {
  return <ReceiptSheet onClose={onClose}>{close => <ReceiptContent api={api} target={target} onNavigate={onNavigate} close={close} />}</ReceiptSheet>;
}

export function ReceiptPage({ api, target, onNavigate }: { api: ApiClient | null; target: ReceiptTarget; onNavigate: Navigate }) {
  const receipts = useReceiptsActivityLink();
  return <ProductPage className="personal-receipt-page"><a className="receipt-link" {...receipts}>{t("personal.views.receipts")}</a><ReceiptContent api={api} target={target} onNavigate={onNavigate} /></ProductPage>;
}

function ReceiptContent({ api, target, onNavigate, close }: { api: ApiClient | null; target: ReceiptTarget; onNavigate: Navigate; close?: ReactNode }) {
  const { receipt, results, version, unseen, isError, refetch } = useReceipt(api, target);
  const markSeen = useMarkSeen(api, target.connectionId);
  useEffect(() => {
    if (unseen && version !== undefined) markSeen(target.contextId, "receipt", target.workItemId, version);
    for (const result of latestReceiptResults(results ?? [])) {
      const subject = result.series_id ?? result.work_item_id;
      if (subject != null && result.unseen) markSeen(result.context_id, "result", subject, result.version);
    }
  }, [markSeen, results, target.contextId, target.workItemId, unseen, version]);
  const live = { connectionId: target.connectionId, contextId: target.contextId, inferenceId: null };
  const focus = receiptActivityFocus(target.workItemId);
  return receipt !== undefined ? <ReceiptView receipt={receipt} close={close} onOpenRow={row => {
    const recordKey = row.item === undefined ? undefined : activityIdentity(row.item);
    onNavigate(live, "records", { ...focus, recordKey });
  }}
    decision={request => <PendingDecision connectionId={target.connectionId} contextId={request.context_id} channelId={request.channel_id} messageId={request.message_id} />}
    onOpenResult={result => onNavigate({ ...live, contextId: result.contextId }, "progress", { kind: "submission", submissionId: result.submissionId })}
    activityLink={<a className="receipt-link" {...activityLink(live, focus, onNavigate)}>{t("personal.receipt.openActivity")}</a>} />
    : <div className="receipt-paper receipt-paper--status">{close}{isError ? <p role="alert">{t("personal.receipt.unavailable")} <Button variant="link" size="sm" onClick={refetch}>{t("personal.retry")}</Button></p> : <LoadingIndicator label={t("personal.receipt.loading")} />}</div>;
}
