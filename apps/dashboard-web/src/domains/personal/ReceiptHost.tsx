import { useEffect, useRef, useState } from "react";
import { X } from "@phosphor-icons/react";
import type { ContextTarget } from "@/app/contextTarget";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useConnectionApi } from "@/app/useConnectionApi";
import type { ApiClient } from "@/infra/platform/apiClient";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { presentedDirectoryStatus, type PresentedAgentStatus } from "./AgentStatusLine";
import { outcomeLabel, TICKET_OUTCOMES } from "./receiptModel";
import type { ReceiptTarget } from "./receiptStore";
import { useReceipt, useWorkspaceReceipts } from "./useReceipt";

type Seen = Readonly<{ state: PresentedAgentStatus["state"]; results: number }>;
type Arrival = Readonly<{ key: string; target: ContextTarget }>;

const stateOf = (item: DashboardContextDirectoryItemViewOutput) => presentedDirectoryStatus({ ...item, lifecycle: "open" }).state;

/** The workspaces whose job just stopped running: it was working and now needs you, failed, or went idle having delivered something new. */
export function arrivals(connectionId: string, items: readonly DashboardContextDirectoryItemViewOutput[], seen: ReadonlyMap<string, Seen>): Arrival[] {
  return items.filter(item => item.layer !== "personal" && item.availability === "available").flatMap(item => {
    const before = seen.get(item.context_id);
    // A finished job is archived at once; what it did is stated, not that it is archived.
    const state = stateOf(item);
    if (before?.state !== "working" || state === "working") return [];
    const delivered = (item.result_head_count ?? 0) > before.results;
    if (!(state === "needs_you" || state === "failed" || (state === "idle" && delivered))) return [];
    return [{ key: JSON.stringify([item.context_id, item.latest_inference?.inference_id ?? null, state]), target: { connectionId, contextId: item.context_id, inferenceId: null } }];
  });
}

/** Watches the workspaces of one connection and offers each arriving receipt once. */
export function ReceiptTicketHost({ connectionId, items }: { connectionId: string | null; items: readonly DashboardContextDirectoryItemViewOutput[] | undefined }) {
  const seen = useRef(new Map<string, Seen>());
  const announced = useRef(new Set<string>());
  const [queue, setQueue] = useState<readonly Arrival[]>([]);
  const { api } = useConnectionApi(connectionId);
  useEffect(() => {
    if (connectionId === null || items === undefined) return;
    const next = arrivals(connectionId, items, seen.current).filter(arrival => !announced.current.has(arrival.key));
    for (const item of items) seen.current.set(item.context_id, { state: stateOf(item), results: item.result_head_count ?? 0 });
    if (next.length === 0) return;
    for (const arrival of next) announced.current.add(arrival.key);
    setQueue(current => [...current, ...next]);
  }, [connectionId, items]);
  const current = queue[0];
  return current === undefined ? null : <ReceiptTicket key={current.key} api={api} target={current.target} onDone={() => setQueue(rest => rest.slice(1))} />;
}

const TICKET_SECONDS = 20;

function ReceiptTicket({ api, target, onDone }: { api: ApiClient | null; target: ContextTarget; onDone: () => void }) {
  const query = useWorkspaceReceipts(api, target);
  const item = [...(query.data?.items ?? [])].reverse().find(row => TICKET_OUTCOMES.has(row.outcome));
  const settled = query.isError || query.isSuccess;
  useEffect(() => { if (settled && item === undefined) onDone(); }, [item, settled]);
  return item === undefined ? null : <ItemReceiptTicket api={api} target={{ ...target, workItemId: item.work_item_id }} onDone={onDone} />;
}

function ItemReceiptTicket({ api, target, onDone }: { api: ApiClient | null; target: ReceiptTarget; onDone: () => void }) {
  const { receipt, isError } = useReceipt(api, target);
  const { openContext } = useWorkspaceNavigation();
  const [out, setOut] = useState(false);
  const announces = receipt !== undefined && TICKET_OUTCOMES.has(receipt.outcome.kind);
  useEffect(() => { if (isError || (receipt !== undefined && !announces)) onDone(); }, [isError, receipt === undefined, announces]);
  useEffect(() => {
    if (!announces) return;
    const frame = requestAnimationFrame(() => setOut(true));
    const timer = window.setTimeout(onDone, TICKET_SECONDS * 1000);
    return () => { cancelAnimationFrame(frame); window.clearTimeout(timer); };
  }, [announces]);
  if (receipt === undefined || !announces) return null;
  return <div className="receipt-ticket" data-out={out} role="status">
    <Button variant="row" className="receipt-ticket-open" aria-label={t("personal.receipt.ticket.open", { workspace: receipt.workspace })} onClick={() => { openContext(target, "progress", { kind: "receipt", workItemId: target.workItemId }); onDone(); }}>
      <b>{t("personal.receipt.ticket.ready", { outcome: outcomeLabel(receipt.outcome.kind) })}</b>
      <span>{receipt.workspace}</span>
    </Button>
    <Button variant="icon" className="receipt-ticket-dismiss" aria-label={t("personal.receipt.close")} onClick={onDone}><X size={14} aria-hidden="true" /></Button>
  </div>;
}
