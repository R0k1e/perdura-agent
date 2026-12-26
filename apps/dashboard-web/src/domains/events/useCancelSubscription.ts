import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { cancelEventUiApiV1ContextsContextIdEventsEventIdCancelPost } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { requireApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";

/** End one subscription. One that is stored damaged is removed. */
export function useCancelSubscription(api: ApiClient | null, target: ContextTarget, eventId: string, onSettled: () => void) {
  const client = useQueryClient();
  return useMutation({ mutationFn: async () => {
    await cancelEventUiApiV1ContextsContextIdEventsEventIdCancelPost(target.contextId, eventId, mutationRequestOptions(createMutationIntent({ contextId: target.contextId, eventId })), requireApiClient(api, "Cancel Context event").fetch);
    await Promise.all([client.invalidateQueries({ queryKey: queryKeys.contextEvents(target.connectionId, target.contextId) }), client.invalidateQueries({ queryKey: queryKeys.contextProgress(target.connectionId, target.contextId) })]);
  }, onSettled });
}
