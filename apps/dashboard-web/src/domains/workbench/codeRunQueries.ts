import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { dashboardContextCodeRun, codeRunFilesUiApiV1ContextsContextIdCodeRunsCodeRunIdFilesGet, dashboardContextCodeRunPrompt, dashboardContextCodeRuns, dashboardContextNamespace, dashboardInferenceRequest, dashboardInferenceRequests } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { requireApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";

const PAGE_SIZE = 100;

/** The CodeRuns of the target's Inference, or of its whole Context when it names none, by number. */
export function useCodeRuns(api: ApiClient | null, target: ContextTarget, enabled = true) {
  return useInfiniteQuery({
    queryKey: [...queryKeys.contextCodeRuns(target.connectionId, target.contextId), "pages", target.inferenceId],
    initialPageParam: null as number | null,
    queryFn: ({ signal, pageParam }) => dashboardContextCodeRuns(target.contextId, { inference_id: target.inferenceId, after: pageParam, limit: PAGE_SIZE }, { signal }, requireApiClient(api, "CodeRuns").fetch),
    getNextPageParam: (page) => page.next_after,
    enabled: enabled && api !== null,
  });
}

/**
 * One short page around a CodeRun: its neighbours and the Context's total, so
 * moving across Inferences never pages the whole Context.
 */
export function useCodeRunNeighbours(api: ApiClient | null, target: ContextTarget, number: number | null) {
  return useQuery({
    queryKey: [...queryKeys.contextCodeRuns(target.connectionId, target.contextId), "around", number],
    queryFn: ({ signal }) => dashboardContextCodeRuns(target.contextId, { after: number === null || number < 2 ? null : number - 2, limit: number === 0 ? 2 : 3 }, { signal }, requireApiClient(api, "CodeRuns").fetch),
    enabled: api !== null && number !== null,
  });
}

export function useCodeRun(api: ApiClient | null, target: ContextTarget, codeRunId: string) {
  return useQuery({
    queryKey: queryKeys.contextCodeRun(target.connectionId, target.contextId, codeRunId),
    queryFn: ({ signal }) => dashboardContextCodeRun(target.contextId, codeRunId, { signal }, requireApiClient(api, "CodeRun").fetch),
    enabled: api !== null && codeRunId !== "",
  });
}

/** What the model read before it submitted this CodeRun. Paged from the raw records, so read only once asked for. */
export function useCodeRunPrompt(api: ApiClient | null, target: ContextTarget, codeRunId: string, enabled: boolean) {
  return useQuery({
    queryKey: [...queryKeys.contextCodeRun(target.connectionId, target.contextId, codeRunId), "prompt"],
    queryFn: ({ signal }) => dashboardContextCodeRunPrompt(target.contextId, codeRunId, { signal }, requireApiClient(api, "CodeRun prompt").fetch),
    enabled: enabled && api !== null,
  });
}

/** The requests the target's Inference sent to its model, newest first. */
export function useInferenceRequests(api: ApiClient | null, target: ContextTarget, enabled: boolean) {
  const inferenceId = target.inferenceId;
  return useInfiniteQuery({
    queryKey: queryKeys.contextInferenceRequests(target.connectionId, target.contextId, inferenceId ?? ""),
    initialPageParam: null as string | null,
    queryFn: ({ signal, pageParam }) => dashboardInferenceRequests(target.contextId, inferenceId ?? "", { before: pageParam }, { signal }, requireApiClient(api, "Inference requests").fetch),
    getNextPageParam: (page) => page.next_before,
    enabled: enabled && api !== null && inferenceId !== null,
  });
}

export function useInferenceRequest(api: ApiClient | null, target: ContextTarget, requestId: string, enabled: boolean) {
  const inferenceId = target.inferenceId;
  return useQuery({
    queryKey: [...queryKeys.contextInferenceRequests(target.connectionId, target.contextId, inferenceId ?? ""), requestId],
    queryFn: ({ signal }) => dashboardInferenceRequest(target.contextId, inferenceId ?? "", requestId, { signal }, requireApiClient(api, "Inference request").fetch),
    enabled: enabled && api !== null && inferenceId !== null,
  });
}

export function useCodeRunFiles(api: ApiClient | null, target: ContextTarget, codeRunId: string, enabled: boolean) {
  return useQuery({
    queryKey: [...queryKeys.contextCodeRun(target.connectionId, target.contextId, codeRunId), "files"],
    queryFn: ({ signal }) => codeRunFilesUiApiV1ContextsContextIdCodeRunsCodeRunIdFilesGet(target.contextId, codeRunId, { signal }, requireApiClient(api, "CodeRun files").fetch),
    enabled: enabled && api !== null,
  });
}

export function useContextNamespace(api: ApiClient | null, target: ContextTarget, codeRunId?: string) {
  return useQuery({
    queryKey: [...queryKeys.contextNamespace(target.connectionId, target.contextId), codeRunId],
    queryFn: ({ signal }) => dashboardContextNamespace(target.contextId, { code_run_id: codeRunId }, { signal }, requireApiClient(api, "Context namespace").fetch),
    enabled: api !== null,
  });
}
