import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useAppServices } from "@/app/providers";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { dashboardContextObservability, dashboardInferenceObservability, dashboardDiagnosticsSystem, dashboardDiagnosticsUsage, dashboardDiagnosticsAttention, dashboardDiagnosticsTraces, dashboardDiagnosticsTrace, latestHealthUiApiV1HealthGet } from "@/generated/ui/client";
import { contextDirectoryQueryOptions, contextRunsQueryOptions } from "@/domains/personal/contextQueries";
import { queryKeys } from "@/infra/query/keys";

const OBSERVABILITY_PAGE_LIMIT = 200;

export function useObservabilityConnectionId(): string {
  return useClientConnectionState().activeConnection?.id ?? "unavailable";
}

export function useRuntimeHealthQuery() {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useQuery({ queryKey: queryKeys.observabilityHealth(connectionId), queryFn: ({ signal }) => latestHealthUiApiV1HealthGet({ signal }, api.fetch) });
}

export function useSystemSummaryQuery() {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useQuery({ queryKey: queryKeys.observabilitySystemSummary(connectionId), queryFn: ({ signal }) => dashboardDiagnosticsSystem({ signal }, api.fetch) });
}

export function useAttentionQuery(scope: { contextId: string | null; inferenceId: string | null }) {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useQuery({ queryKey: queryKeys.observabilityAttention(connectionId, scope.contextId, scope.inferenceId), queryFn: ({ signal }) => dashboardDiagnosticsAttention({ context_id: scope.contextId, inference_id: scope.inferenceId, limit: 200 }, { signal }, api.fetch) });
}

export function useUsageQuery(scope: { contextId: string | null; inferenceId: string | null }) {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useQuery({ queryKey: queryKeys.observabilityUsage(connectionId, scope.contextId, scope.inferenceId), queryFn: ({ signal }) => dashboardDiagnosticsUsage({ context_id: scope.contextId, inference_id: scope.inferenceId }, { signal }, api.fetch) });
}

export function useTracesQuery(scope: { contextId: string | null; inferenceId: string | null }) {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useQuery({ queryKey: queryKeys.observabilityTraces(connectionId, scope.contextId, scope.inferenceId), queryFn: ({ signal }) => dashboardDiagnosticsTraces({ limit: 20, context_id: scope.contextId, inference_id: scope.inferenceId }, { signal }, api.fetch) });
}

export function useTraceDetailQuery(traceId: string | null) {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useQuery({ queryKey: queryKeys.observabilityTraceDetail(connectionId, traceId ?? "none"), queryFn: ({ signal }) => { if (traceId === null) throw new Error("A trace read requires its exact Trace ID"); return dashboardDiagnosticsTrace(traceId, { signal }, api.fetch); }, enabled: traceId !== null });
}

export function useContextObservabilityQuery(contextId: string, options?: { enabled?: boolean }) {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useInfiniteQuery({
    queryKey: queryKeys.observabilityContext(connectionId, contextId),
    initialPageParam: undefined as number | undefined,
    queryFn: ({ pageParam, signal }) =>
      dashboardContextObservability(
        contextId,
        { after: pageParam, limit: OBSERVABILITY_PAGE_LIMIT },
        { signal },
        api.fetch,
      ),
    getNextPageParam: (lastPage) => lastPage.next_after ?? undefined,
    enabled: options?.enabled ?? true,
  });
}

export function useRunObservabilityQuery(contextId: string, inferenceId: string) {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useInfiniteQuery({
    queryKey: queryKeys.observabilityRun(connectionId, contextId, inferenceId),
    initialPageParam: undefined as number | undefined,
    queryFn: ({ pageParam, signal }) =>
      dashboardInferenceObservability(
        contextId,
        inferenceId,
        { after: pageParam, limit: OBSERVABILITY_PAGE_LIMIT },
        { signal },
        api.fetch,
      ),
    getNextPageParam: (lastPage) => lastPage.next_after ?? undefined,
  });
}

export function useObservabilityContextsQuery() {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useQuery({ ...contextDirectoryQueryOptions(api, connectionId), select: (document) => document.items });
}

export function useObservabilityContextRunsQuery(contextId: string | null) {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  return useQuery({ ...contextRunsQueryOptions(api, contextId === null ? null : { connectionId, contextId, inferenceId: null }), select: (document) => document.items });
}
