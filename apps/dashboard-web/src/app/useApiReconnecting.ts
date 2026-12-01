import { useCallback, useSyncExternalStore } from "react";
import { apiIsReconnecting, subscribeApiConnectivity, type ApiClient } from "@/infra/platform/apiClient";

export function useApiReconnecting(api: ApiClient): boolean {
  return useSyncExternalStore(
    useCallback((listener: () => void) => subscribeApiConnectivity(api, listener), [api]),
    () => apiIsReconnecting(api),
    () => false,
  );
}
