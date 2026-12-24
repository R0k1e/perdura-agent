import { useQuery } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { getContextMemoryUiApiV1ContextsContextIdMemoryGet, getContextMemoryConceptUiApiV1ContextsContextIdMemoryConceptsPathGet } from "@/generated/ui/client";
import { requireApiClient, type ApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";

export function useContextMemoryQuery(api: ApiClient | null, target: ContextTarget) {
  return useQuery({ queryKey: queryKeys.contextMemory(target.connectionId, target.contextId), queryFn: ({ signal }) => getContextMemoryUiApiV1ContextsContextIdMemoryGet(target.contextId, { signal }, requireApiClient(api, "Context memory").fetch), enabled: api !== null && target.inferenceId === null });
}
export function useContextMemoryConceptQuery(api: ApiClient | null, target: ContextTarget, path: string) {
  return useQuery({ queryKey: [...queryKeys.contextMemory(target.connectionId, target.contextId), "concept", path], queryFn: ({ signal }) => getContextMemoryConceptUiApiV1ContextsContextIdMemoryConceptsPathGet(target.contextId, path, { signal }, requireApiClient(api, "Context memory concept").fetch), enabled: api !== null && target.inferenceId === null });
}
