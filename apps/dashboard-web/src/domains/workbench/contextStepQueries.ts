import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { dashboardContextWorkspaceSteps, dashboardContextSteps, dashboardContextStep, dashboardContextStepDetail, dashboardContextStepFullContext, evidenceUiApiV1ContextsContextIdRunsRunIdStepsStepIdFilesEvidenceGet } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { requireApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";

function stepOwner(target: ContextTarget) {
  if (target.runId === null) throw new Error("Recorded Step queries require their exact Run owner");
  return { contextId: target.contextId, runId: target.runId };
}

export function useContextSteps(api: ApiClient | null, target: ContextTarget, enabled = true) {
  return useInfiniteQuery({ queryKey: [...queryKeys.contextRun(target.connectionId, target.contextId, target.runId ?? "none"), "steps"], initialPageParam: null as string | null, queryFn: ({ signal, pageParam }) => { const owner = stepOwner(target); return dashboardContextSteps(owner.contextId, owner.runId, { after: pageParam, limit: 100 }, { signal }, requireApiClient(api, "Run Steps").fetch); }, getNextPageParam: (page) => page.next_after, enabled: enabled && api !== null && target.runId !== null });
}

function workspaceStepsKey(target: ContextTarget) {
  return [...queryKeys.contextScope(target.connectionId, target.contextId), "workspace-steps"] as const;
}

/** Every Step of the workspace in conversation order, across its Runs, for the Step picker. */
export function useWorkspaceSteps(api: ApiClient | null, target: ContextTarget, enabled = true) {
  return useInfiniteQuery({ queryKey: [...workspaceStepsKey(target), "pages"], initialPageParam: null as number | null, queryFn: ({ signal, pageParam }) => dashboardContextWorkspaceSteps(target.contextId, { after_seq: pageParam, limit: 100 }, { signal }, requireApiClient(api, "Workspace Steps").fetch), getNextPageParam: (page) => page.next_after_seq, enabled: enabled && api !== null });
}

/**
 * One short page around a Step: its neighbours and the workspace's total, so
 * stepping across Runs never pages the whole workspace.
 */
export function useStepNeighbours(api: ApiClient | null, target: ContextTarget, stepSeq: number | null) {
  return useQuery({
    queryKey: [...workspaceStepsKey(target), "around", stepSeq],
    queryFn: ({ signal }) => dashboardContextWorkspaceSteps(target.contextId, { after_seq: stepSeq === null || stepSeq < 2 ? null : stepSeq - 2, limit: stepSeq === 0 ? 2 : 3 }, { signal }, requireApiClient(api, "Workspace Steps").fetch),
    enabled: api !== null && stepSeq !== null,
  });
}

export function useContextStep(api: ApiClient | null, target: ContextTarget, stepId: string) {
  return useQuery({ queryKey: queryKeys.contextStep(target.connectionId, target.contextId, target.runId ?? "none", stepId), queryFn: ({ signal }) => { const owner = stepOwner(target); return dashboardContextStep(owner.contextId, owner.runId, stepId, { signal }, requireApiClient(api, "Recorded Step").fetch); }, enabled: api !== null && target.runId !== null && stepId !== "" });
}

export function useContextStepDetail(api: ApiClient | null, target: ContextTarget, stepId: string) {
  return useQuery({ queryKey: [...queryKeys.contextStep(target.connectionId, target.contextId, target.runId ?? "none", stepId), "detail"], queryFn: ({ signal }) => { const owner = stepOwner(target); return dashboardContextStepDetail(owner.contextId, owner.runId, stepId, { signal }, requireApiClient(api, "Recorded Step detail").fetch); }, enabled: api !== null && target.runId !== null && stepId !== "" });
}

export function useContextStepFullContext(api: ApiClient | null, target: ContextTarget, stepId: string) {
  return useQuery({ queryKey: [...queryKeys.contextStep(target.connectionId, target.contextId, target.runId ?? "none", stepId), "full-context"], queryFn: ({ signal }) => { const owner = stepOwner(target); return dashboardContextStepFullContext(owner.contextId, owner.runId, stepId, { signal }, requireApiClient(api, "Recorded Step context").fetch); }, enabled: api !== null && target.runId !== null && stepId !== "" });
}

export function useContextStepFileEvidence(api: ApiClient | null, target: ContextTarget, stepId: string) {
  return useQuery({ queryKey: [...queryKeys.contextStep(target.connectionId, target.contextId, target.runId ?? "none", stepId), "file-evidence"], queryFn: ({ signal }) => { const owner = stepOwner(target); return evidenceUiApiV1ContextsContextIdRunsRunIdStepsStepIdFilesEvidenceGet(owner.contextId, owner.runId, stepId, { signal }, requireApiClient(api, "Recorded Step file changes").fetch); }, enabled: api !== null && target.runId !== null && stepId !== "" });
}
