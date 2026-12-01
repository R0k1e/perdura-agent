import { useQuery } from "@tanstack/react-query";
import { useAppServices } from "@/app/providers";
import { useClientConnectionState } from "@/app/clientConnectionState";
import type { ApiClient } from "@/infra/platform/apiClient";
import { setupStatusUiApiV1SetupStatusGet } from "@/generated/ui/client";
import { queryKeys } from "@/infra/query/keys";

export function setupStatusQueryOptions(api: ApiClient, connectionId: string) {
  return {
    queryKey: queryKeys.setupStatus(connectionId),
    queryFn: ({ signal }: { signal: AbortSignal }) => setupStatusUiApiV1SetupStatusGet({ signal }, api.fetch),
  };
}

export function useSetupStatusQuery(options?: { enabled?: boolean }) {
  const { api } = useAppServices();
  const { activeConnection } = useClientConnectionState();
  return useQuery({
    ...setupStatusQueryOptions(api, activeConnection?.id ?? "inactive"),
    enabled: options?.enabled ?? true,
  });
}
