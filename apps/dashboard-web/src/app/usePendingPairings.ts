import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useAppServices } from "./providers";
import { useClientConnectionState } from "./clientConnectionState";
import { queryKeys } from "@/infra/query/keys";
import { backendPendingPairing, allowBackendPairingEndpointUiApiV1BackendPairingPairingIdAllowPost, denyBackendPairingEndpointUiApiV1BackendPairingPairingIdDenyPost } from "@/generated/ui/client";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";

/** Devices waiting for this computer's answer, and the one way to give it. Only a loopback operator is asked. */
export function usePendingPairings() {
  const { api, runtime } = useAppServices();
  const { activeConnection } = useClientConnectionState();
  const queryClient = useQueryClient();
  const local = ["127.0.0.1", "localhost"].includes(new URL(api.rootUrl()).hostname);
  const key = queryKeys.backendPairing(activeConnection?.id ?? "inactive");
  const requests = useQuery({
    queryKey: key,
    enabled: local && activeConnection !== null,
    queryFn: ({ signal }) => backendPendingPairing({ signal }, api.fetch),
  });
  const pending = requests.data ?? [];
  const decision = useMutation({
    mutationFn: (intent: MutationIntent<{ id: string; allow: boolean }>) => (intent.allow
      ? allowBackendPairingEndpointUiApiV1BackendPairingPairingIdAllowPost
      : denyBackendPairingEndpointUiApiV1BackendPairingPairingIdDenyPost)(intent.id, mutationRequestOptions(intent), api.fetch),
    onSuccess: (_response, intent) => {
      queryClient.setQueryData(key, (current: typeof requests.data) => current?.filter((device) => device.pairing_id !== intent.id));
    },
    onSettled: async () => {
      await queryClient.invalidateQueries({ queryKey: key });
      void queryClient.invalidateQueries({ queryKey: queryKeys.backendSection(activeConnection?.id ?? "inactive", runtime.mode) });
    },
  });
  const first = pending[0];
  useEffect(() => {
    if (first === undefined) return;
    const timer = window.setTimeout(() => { void requests.refetch(); }, first.expires_in_seconds * 1000);
    return () => window.clearTimeout(timer);
  }, [first, requests.refetch]);
  const decide = (id: string, allow: boolean) => {
    if (!decision.isPending) decision.mutate(createMutationIntent({ id, allow }));
  };
  return { local, pending: local ? pending : [], deciding: decision.isPending, failure: decision.error, decide };
}
