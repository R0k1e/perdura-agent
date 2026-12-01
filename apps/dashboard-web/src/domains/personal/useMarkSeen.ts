import { useCallback, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { dashboardContextSeen } from "@/generated/ui/client";
import type { DashboardSeenKind } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";

/** The reads whose items carry `unseen`. */
const SEEN_READS = ["attention", "applications", "results", "workspace-results", "receipts"];

/**
 * Records that the person has opened a receipt, result or application at a version.
 * Opening is the one rule: a list that shows the subject does not mark it. The
 * Instance stores the answer, so the desktop and the phone read the same dots.
 */
export function useMarkSeen(api: ApiClient | null, connectionId: string | null) {
  const queryClient = useQueryClient();
  const sent = useRef(new Set<string>());
  return useCallback((contextId: string, kind: DashboardSeenKind, subject: string, version: number): void => {
    if (api === null || connectionId === null) return;
    const identity = JSON.stringify([connectionId, contextId, kind, subject, version]);
    if (sent.current.has(identity)) return;
    sent.current.add(identity);
    void dashboardContextSeen(contextId, { kind, subject, version }, mutationRequestOptions(createMutationIntent({ contextId, kind, subject, version })), api.fetch).then(
      () => queryClient.invalidateQueries({
        predicate: (query) => query.queryKey[0] === "contexts" && query.queryKey[1] === connectionId && SEEN_READS.some((read) => query.queryKey.includes(read)),
      }),
      () => { sent.current.delete(identity); },
    );
  }, [api, connectionId, queryClient]);
}
