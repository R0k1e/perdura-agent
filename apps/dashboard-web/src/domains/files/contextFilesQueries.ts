import { useQuery } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import {
  contextRootsUiApiV1ContextsContextIdFilesRootsGet,
  inferenceRootsUiApiV1ContextsContextIdInferencesInferenceIdFilesRootsGet,
  contextTreeUiApiV1ContextsContextIdFilesTreeGet,
  inferenceTreeUiApiV1ContextsContextIdInferencesInferenceIdFilesTreeGet,
} from "@/generated/ui/client";
import type { FilesystemRoot } from "@/generated/ui/schemas";
import { requireApiClient, type ApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { useContextDetailQuery } from "@/domains/personal/contextQueries";

export type FileLocation = Readonly<{ root: FilesystemRoot; path: string }>;

export function useContextFileRoots(api: ApiClient | null, target: ContextTarget) {
  return useQuery({
    queryKey: queryKeys.contextFileRoots(target.connectionId, target.contextId, target.inferenceId),
    queryFn: ({ signal }) => {
      const client = requireApiClient(api, "contextFileRoots");
      return target.inferenceId === null ? contextRootsUiApiV1ContextsContextIdFilesRootsGet(target.contextId, { signal }, client.fetch) : inferenceRootsUiApiV1ContextsContextIdInferencesInferenceIdFilesRootsGet(target.contextId, target.inferenceId, { signal }, client.fetch);
    },
    enabled: api !== null,
  });
}

export function useContextFileTree(api: ApiClient | null, target: ContextTarget, location: FileLocation | null) {
  return useQuery({
    queryKey: queryKeys.contextFileTree(target.connectionId, target.contextId, target.inferenceId, location?.root ?? "none", location?.path ?? ""),
    queryFn: ({ signal }) => {
      const client = requireApiClient(api, "contextFileTree");
      if (location === null) throw new Error("A file tree read requires an explicit root");
      const params = { root: location.root, path: location.path };
      return target.inferenceId === null ? contextTreeUiApiV1ContextsContextIdFilesTreeGet(target.contextId, params, { signal }, client.fetch) : inferenceTreeUiApiV1ContextsContextIdInferencesInferenceIdFilesTreeGet(target.contextId, target.inferenceId, params, { signal }, client.fetch);
    },
    enabled: api !== null && location !== null,
  });
}

/** The existing Host folder this Context's workspace works in, if it has one. */
export function useContextWorkspaceFolder(api: ApiClient | null, target: ContextTarget) {
  return useContextDetailQuery(api, target).data?.workspace_folder ?? null;
}
