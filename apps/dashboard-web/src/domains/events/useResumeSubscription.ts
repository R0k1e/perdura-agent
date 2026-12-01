import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { resumeEventUiApiV1ContextsContextIdEventsEventIdResumePost } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { requireApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";

/** Resume one paused subscription; it fires again from its next regular time. */
export function useResumeSubscription(api: ApiClient | null, target: ContextTarget, eventId: string) {
  const client = useQueryClient();
  return useMutation({ mutationFn: async () => {
    await resumeEventUiApiV1ContextsContextIdEventsEventIdResumePost(target.contextId, eventId, mutationRequestOptions(createMutationIntent({ contextId: target.contextId, eventId })), requireApiClient(api, "Resume Context event").fetch);
    await Promise.all([client.invalidateQueries({ queryKey: queryKeys.contextEvents(target.connectionId, target.contextId) }), client.invalidateQueries({ queryKey: queryKeys.contextProgress(target.connectionId, target.contextId) })]);
  } });
}
