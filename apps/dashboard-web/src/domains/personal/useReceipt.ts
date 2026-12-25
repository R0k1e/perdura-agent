import { queryOptions, useQueries, useQuery } from "@tanstack/react-query";
import { dashboardItemReceipt, dashboardWorkspaceReceipts } from "@/generated/ui/client";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";
import type { ContextTarget } from "@/app/contextTarget";
import { t } from "@/infra/i18n/t";
import { requireApiClient, type ApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { jobRecord } from "./jobRecord";
import { buildReceipt } from "./receiptModel";
import type { ReceiptTarget } from "./receiptStore";
import { failureCause } from "./runFailure";

type ReceiptWindow = { since: number; until: number; include_open: boolean };

export function workspaceReceiptOptions(api: ApiClient | null, target: ContextTarget | null, window?: ReceiptWindow) {
  return queryOptions({
    queryKey: [...queryKeys.workspaceReceipts(target?.connectionId ?? "none", target?.contextId ?? "none"), ...window === undefined ? [] : [window]],
    queryFn: ({ signal }) => dashboardWorkspaceReceipts(target?.contextId ?? "", window, { signal }, requireApiClient(api, "workspaceReceipts").fetch),
    enabled: api !== null && target !== null,
  });
}

export function useWorkspaceReceipts(api: ApiClient | null, target: ContextTarget | null) {
  return useQuery(workspaceReceiptOptions(api, target));
}

export function useWorkReceiptPages(api: ApiClient | null, target: ContextTarget, directory: readonly DashboardContextDirectoryItemViewOutput[]) {
  const source = directory.find(item => item.context_id === target.contextId);
  const ids = source?.layer === "personal" ? [] : [target.contextId, ...(source?.descendant_context_ids ?? [])];
  return useQueries({ queries: ids.map(contextId => workspaceReceiptOptions(api, { ...target, contextId })) });
}

export function useReceipt(api: ApiClient | null, target: ReceiptTarget | null) {
  const query = useQuery({
    queryKey: queryKeys.itemReceipt(target?.connectionId ?? "none", target?.contextId ?? "none", target?.workItemId ?? "none"),
    queryFn: ({ signal }) => dashboardItemReceipt(target?.contextId ?? "", target?.workItemId ?? "", { signal }, requireApiClient(api, "itemReceipt").fetch),
    enabled: api !== null && target !== null,
  });
  const data = query.data;
  const stopCause = data?.stopped_run?.phase === "failed" ? failureCause(data.stopped_run) : null;
  const receipt = data === undefined ? undefined : buildReceipt({
    workspace: data.workspace_title,
    workItem: data.item.goal,
    summary: data.item.summary,
    record: jobRecord(data.activity, () => data.stopped_run?.inference_id ?? null, data.code_run_counts, data.event_fire_counts),
    stopCause,
    results: data.item.results,
    outcome: {
      kind: data.item.outcome,
      why: data.item.cancellation_note ?? data.cancellation_note ?? stopCause ?? (data.stopped_run?.phase === "cancelled" ? t("personal.receipt.why.stopped") : null),
    },
  });
  return { receipt, results: data?.item.results, version: data?.item.version, unseen: data?.item.unseen, isError: query.isError, refetch: () => { void query.refetch(); } };
}
