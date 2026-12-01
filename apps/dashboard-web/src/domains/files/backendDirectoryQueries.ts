import { useQuery } from "@tanstack/react-query";
import { dashboardFilesystemDirectories } from "@/generated/ui/client";
import { requireApiClient, type ApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";

export function useBackendDirectoryLevelQuery(api: ApiClient | null, connectionId: string, path: string | null, enabled: boolean) {
  return useQuery({ queryKey: queryKeys.backendDirectoryLevel(connectionId, path), queryFn: ({ signal }) => dashboardFilesystemDirectories(path === null ? undefined : { path }, { signal }, requireApiClient(api, "Host directory picker").fetch), enabled: enabled && api !== null, retry: false });
}
