import { useQuery } from "@tanstack/react-query";
import { useAppServices } from "@/app/providers";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { readConfiguredClientHost, type ClientHostKind } from "@/app/env";
import { readBackendSectionEndpointUiApiV1BackendSectionGet } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import type { BackendSectionView } from "@/generated/ui/schemas";

function useBackendSectionRead(api: ApiClient | null, connectionId: string, surface: ClientHostKind, enabled: boolean) {
  return useQuery<BackendSectionView>({
    enabled: api !== null && enabled,
    refetchOnWindowFocus: true,
    refetchInterval: (query) => query.state.data?.access.phase === "opening" ? 1000 : false,
    queryKey: queryKeys.backendSection(connectionId, surface),
    queryFn: ({ signal }) => {
      if (api === null) throw new Error("A backend read requires a connection");
      return readBackendSectionEndpointUiApiV1BackendSectionGet({ surface_kind: surface }, { signal }, api.fetch);
    },
  });
}

export function useBackendSectionQuery(options?: { enabled?: boolean }) {
  const { runtime, api } = useAppServices();
  const { activeConnection } = useClientConnectionState();
  return useBackendSectionRead(api, activeConnection?.id ?? "inactive", runtime.mode, activeConnection !== null && (options?.enabled ?? true));
}

/** Read the same backend access projection for the connection owning a scoped view. */
export function useConnectionBackendSectionQuery(api: ApiClient | null, connectionId: string) {
  return useBackendSectionRead(api, connectionId, readConfiguredClientHost(), true);
}
