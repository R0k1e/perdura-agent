import { useQuery } from "@tanstack/react-query";
import { useAppServices } from "@/app/providers";
import { useClientConnectionState } from "@/app/clientConnectionState";
import type { ApiClient } from "@/infra/platform/apiClient";
import {
  settingsOptionsCatalogEndpointUiApiV1SettingsOptionsGet,
  setupConfigUiApiV1SetupConfigGet,
} from "@/generated/ui/client";
import { queryKeys } from "@/infra/query/keys";

export function setupConfigQueryOptions(api: ApiClient, connectionId: string) {
  return {
    queryKey: queryKeys.setupConfig(connectionId),
    queryFn: ({ signal }: { signal: AbortSignal }) => setupConfigUiApiV1SetupConfigGet({ signal }, api.fetch),
  };
}

export function setupProviderOptionsCatalogQueryOptions(
  api: ApiClient,
  connectionId: string,
) {
  return {
    queryKey: queryKeys.providerOptionsCatalog(connectionId),
    queryFn: ({ signal }: { signal: AbortSignal }) => settingsOptionsCatalogEndpointUiApiV1SettingsOptionsGet({ signal }, api.fetch),
  };
}

// Both hooks are mounted only by the setup page, which needs the answer as soon
// as it renders. The gate they used to carry switched them off in the retired
// `demo-standalone` runtime; nothing has held them back since it went, and
// `useSetupStatusQuery` is the one that still takes a gate, because the overlay
// asks for the status only while it is open.
export function useSetupConfigQuery() {
  const { api } = useAppServices();
  const { activeConnection } = useClientConnectionState();
  return useQuery(setupConfigQueryOptions(api, activeConnection?.id ?? "inactive"));
}

export function useSetupProviderOptionsCatalogQuery(connectionId: string) {
  const { api } = useAppServices();
  return useQuery(setupProviderOptionsCatalogQueryOptions(api, connectionId));
}
