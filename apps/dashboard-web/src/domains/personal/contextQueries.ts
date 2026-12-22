import { useContext } from "react";
import { t } from "@/infra/i18n/t";
import type { DashboardContextDetailViewOutput, DashboardContextDirectoryItemViewOutput, DashboardContextResultViewOutput } from "@/generated/ui/schemas";
import { QueryClientContext, queryOptions, useQuery, keepPreviousData } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import {
  dashboardWorkspaceApplications,
  dashboardContextState,
  dashboardWorkspacesList,
  dashboardPersonalContextUiApiV1PersonalContextGet,
  dashboardPersonalDelegations,
  dashboardContextUiApiV1ContextsContextIdGet,
  dashboardContextResultsUiApiV1ContextsContextIdResultsGet,
  dashboardContextResultUiApiV1ContextsContextIdResultsResultIdGet,
  dashboardContextInferencesUiApiV1ContextsContextIdInferencesGet,
  dashboardContextInferenceUiApiV1ContextsContextIdInferencesInferenceIdGet,
  dashboardContextApplicationsUiApiV1ContextsContextIdApplicationsGet,
  dashboardAttentionUiApiV1AttentionGet,
  dashboardContextProgressUiApiV1ContextsContextIdProgressGet,
  contextResourceUiApiV1ContextsContextIdResourcesResourceIdGet,
  dashboardWorkspaceResultsUiApiV1ContextsContextIdWorkspaceResultsGet,
} from "@/generated/ui/client";
import { requireApiClient, type ApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";

export function useContextAttentionQuery(api: ApiClient | null, connectionId: string | null) {
  return useQuery({
    queryKey: queryKeys.contextAttention(connectionId ?? "none"),
    queryFn: ({ signal }) => dashboardAttentionUiApiV1AttentionGet({ signal }, requireApiClient(api, "contextAttention").fetch),
    enabled: api !== null && connectionId !== null,
  });
}

/** Every open workspace's own apps, for the top-level Apps center. */
export function useWorkspaceApplicationsQuery(api: ApiClient | null, connectionId: string | null) {
  return useQuery({
    queryKey: queryKeys.workspaceApplications(connectionId ?? "none"),
    queryFn: ({ signal }) => dashboardWorkspaceApplications({ signal }, requireApiClient(api, "workspaceApplications").fetch),
    enabled: api !== null && connectionId !== null,
  });
}

export function useContextProgressQuery(api: ApiClient | null, target: ContextTarget | null) {
  return useQuery({
    queryKey: queryKeys.contextProgress(target?.connectionId ?? "none", target?.contextId ?? "none"),
    queryFn: ({ signal }) => dashboardContextProgressUiApiV1ContextsContextIdProgressGet(target?.contextId ?? "", { signal }, requireApiClient(api, "contextProgress").fetch),
    enabled: api !== null && target !== null,
  });
}

export function contextDirectoryQueryOptions(api: ApiClient | null, connectionId: string | null, includeHome = false) {
  return queryOptions({
    queryKey: (includeHome ? queryKeys.homeDirectory : queryKeys.contextDirectory)(connectionId ?? "none"),
    queryFn: ({ signal }) => dashboardWorkspacesList(includeHome ? { include_home: true } : undefined, { signal }, requireApiClient(api, "contextDirectory").fetch),
    enabled: api !== null && connectionId !== null,
  });
}

export function useContextDirectoryQuery(api: ApiClient | null, connectionId: string | null, includeHome = false) {
  return useQuery(contextDirectoryQueryOptions(api, connectionId, includeHome));
}

export function personalContextQueryOptions(api: ApiClient | null, connectionId: string | null) {
  return queryOptions({
    queryKey: queryKeys.personalContext(connectionId ?? "none"),
    queryFn: ({ signal }) => dashboardPersonalContextUiApiV1PersonalContextGet({ signal }, requireApiClient(api, "personalContext").fetch),
    enabled: api !== null && connectionId !== null,
  });
}

export function usePersonalContextQuery(api: ApiClient | null, connectionId: string | null) {
  return useQuery(personalContextQueryOptions(api, connectionId));
}

export function usePersonalDelegationsQuery(api: ApiClient | null, connectionId: string, requestIds: readonly string[]) {
  return useQuery({
    queryKey: queryKeys.personalDelegations(connectionId, requestIds),
    queryFn: async ({ signal }) => {
      const fetch = requireApiClient(api, "personalDelegations").fetch;
      const batches = Array.from({ length: Math.ceil(requestIds.length / 80) }, (_, index) =>
        requestIds.slice(index * 80, (index + 1) * 80),
      );
      return (await Promise.all(batches.map(request_message_id =>
        dashboardPersonalDelegations({ request_message_id }, { signal }, fetch),
      ))).flat();
    },
    enabled: api !== null && requestIds.length > 0,
  });
}

export function contextApplicationsQueryOptions(api: ApiClient | null, target: ContextTarget | null) {
  return queryOptions({
    queryKey: queryKeys.contextApplications(target?.connectionId ?? "none", target?.contextId ?? "none", target?.inferenceId ?? null),
    queryFn: ({ signal }) => dashboardContextApplicationsUiApiV1ContextsContextIdApplicationsGet(target?.contextId ?? "", target?.inferenceId === null || target === null ? undefined : { inference_id: target.inferenceId }, { signal }, requireApiClient(api, "contextApplications").fetch),
    enabled: api !== null && target !== null,
  });
}

export function useContextApplicationsQuery(api: ApiClient | null, target: ContextTarget | null) {
  return useQuery(contextApplicationsQueryOptions(api, target));
}

export function useContextDetailQuery(api: ApiClient | null, target: ContextTarget | null) {
  return useQuery({
    queryKey: queryKeys.contextDetail(target?.connectionId ?? "none", target?.contextId ?? "none"),
    queryFn: ({ signal }) => dashboardContextUiApiV1ContextsContextIdGet(target?.contextId ?? "", { signal }, requireApiClient(api, "contextDetail").fetch),
    enabled: api !== null && target !== null,
  });
}

export function contextResultsQueryOptions(api: ApiClient | null, target: ContextTarget | null) {
  return queryOptions({
    queryKey: queryKeys.contextResults(target?.connectionId ?? "none", target?.contextId ?? "none"),
    queryFn: ({ signal }) => dashboardContextResultsUiApiV1ContextsContextIdResultsGet(target?.contextId ?? "", { signal }, requireApiClient(api, "contextResults").fetch),
    enabled: api !== null && target !== null,
  });
}

export function useContextResultsQuery(api: ApiClient | null, target: ContextTarget | null) {
  return useQuery(contextResultsQueryOptions(api, target));
}

/** The current results of a workspace member's whole workspace; Personal has no workspace, so it reads its own. */
export function useWorkspaceResultsQuery(api: ApiClient | null, target: ContextTarget | null) {
  const personal = usePersonalContextQuery(api, target?.connectionId ?? "none");
  const isPersonal = target !== null && personal.data?.context_id === target.contextId;
  const own = useQuery({ ...contextResultsQueryOptions(api, target), enabled: api !== null && target !== null && isPersonal });
  const workspace = useQuery({
    queryKey: queryKeys.workspaceResults(target?.connectionId ?? "none", target?.contextId ?? "none"),
    queryFn: ({ signal }) => dashboardWorkspaceResultsUiApiV1ContextsContextIdWorkspaceResultsGet(target?.contextId ?? "", { signal }, requireApiClient(api, "workspaceResults").fetch),
    enabled: api !== null && target !== null && personal.isSuccess && !isPersonal,
  });
  return isPersonal ? own.data?.items : workspace.data?.items;
}

export function useContextResultQuery(api: ApiClient | null, target: ContextTarget | null, submissionId: string | null) {
  return useQuery({
    queryKey: queryKeys.contextResult(target?.connectionId ?? "none", target?.contextId ?? "none", submissionId ?? "none"),
    queryFn: ({ signal }) => dashboardContextResultUiApiV1ContextsContextIdResultsResultIdGet(target?.contextId ?? "", submissionId ?? "", { signal }, requireApiClient(api, "contextResult").fetch),
    enabled: api !== null && target !== null && submissionId !== null,
    // Choosing another version keeps the dialog on the one being left until the next has arrived.
    placeholderData: keepPreviousData,
  });
}

/** A result's body: the text of its primary file, which the result view names. A result is immutable, so is this. */
export function useSubmissionPrimaryText(api: ApiClient | null, connectionId: string, submission: Pick<DashboardContextResultViewOutput, "context_id" | "primary_resource_id">) {
  const resourceId = submission.primary_resource_id ?? null;
  return useQuery({
    queryKey: queryKeys.contextResourceText(connectionId, submission.context_id, resourceId ?? "none"),
    queryFn: async ({ signal }) => (await contextResourceUiApiV1ContextsContextIdResourcesResourceIdGet(submission.context_id, resourceId ?? "", { signal }, requireApiClient(api, "contextResourceText").fetch)).text(),
    enabled: api !== null && resourceId !== null,
    staleTime: Infinity,
  });
}

export function contextRunsQueryOptions(api: ApiClient | null, target: ContextTarget | null) {
  return queryOptions({
    queryKey: queryKeys.contextInferences(target?.connectionId ?? "none", target?.contextId ?? "none"),
    queryFn: ({ signal }) => dashboardContextInferencesUiApiV1ContextsContextIdInferencesGet(target?.contextId ?? "", { signal }, requireApiClient(api, "contextRuns").fetch),
    enabled: api !== null && target !== null,
  });
}

export function useContextRunsQuery(api: ApiClient | null, target: ContextTarget | null) { return useQuery(contextRunsQueryOptions(api, target)); }

export function useContextRunQuery(api: ApiClient | null, target: ContextTarget | null) {
  return useQuery({
    queryKey: queryKeys.contextInference(target?.connectionId ?? "none", target?.contextId ?? "none", target?.inferenceId ?? "none"),
    queryFn: ({ signal }) => dashboardContextInferenceUiApiV1ContextsContextIdInferencesInferenceIdGet(target?.contextId ?? "", target?.inferenceId ?? "", { signal }, requireApiClient(api, "contextRun").fetch),
    enabled: api !== null && target !== null && target.inferenceId !== null,
  });
}

export function useContextStateQuery(api: ApiClient | null, target: ContextTarget) {
  return useQuery({
    queryKey: queryKeys.contextState(target.connectionId, target.contextId),
    queryFn: async ({ signal }) => {
      const state = await dashboardContextState(target.contextId, { signal }, requireApiClient(api, "contextState").fetch);
      if (state.context_id !== target.contextId) throw new Error("Context state returned another owner");
      return state;
    },
    enabled: api !== null && target.inferenceId === null,
  });
}


export function viewWorkspaceTitle(item?: Readonly<{ context_id: string; title?: string | null; instructions?: string | null }>): string {
  if (item?.title?.trim() && item.title !== item.context_id) return item.title;
  return item?.instructions?.trim() || t("personal.unknownWorkSource");
}

/**
 * A previous detail read may identify a source; it never supplies availability.
 * Without one, the directory row names it, which for a workspace whose owner
 * cannot open is its provisioning record.
 */
export function useContextTitle() {
  const client = useContext(QueryClientContext);
  return (connectionId: string, contextId: string, observed?: string | null): string => {
    if (observed !== undefined) return observed?.trim() && observed !== contextId ? observed : t("personal.unknownWorkSource");
    const cached = client?.getQueryData<DashboardContextDetailViewOutput>(queryKeys.contextDetail(connectionId, contextId));
    if (cached !== undefined) return viewWorkspaceTitle(cached);
    const listed = [queryKeys.contextDirectory(connectionId), queryKeys.homeDirectory(connectionId)]
      .flatMap(key => client?.getQueryData<{ items: readonly DashboardContextDirectoryItemViewOutput[] }>(key)?.items ?? [])
      .find(item => item.context_id === contextId);
    return viewWorkspaceTitle(listed);
  };
}
