import { useQuery } from "@tanstack/react-query";
import type { ApiClient } from "@/infra/platform/apiClient";
import { requireApiClient } from "@/infra/platform/apiClient";
import { eventActivityUiApiV1ContextsContextIdEventsActivityGet, listEventsUiApiV1ContextsContextIdEventsGet, unreadableEventsUiApiV1ContextsContextIdEventsUnreadableGet } from "@/generated/ui/client";
import type { ContextTarget } from "@/app/contextTarget";
import { queryKeys } from "@/infra/query/keys";

export function useContextEvents(api: ApiClient | null, target: ContextTarget) {
  return useQuery({ queryKey: queryKeys.contextEvents(target.connectionId, target.contextId), queryFn: ({ signal }) => listEventsUiApiV1ContextsContextIdEventsGet(target.contextId, { signal }, requireApiClient(api, "Context events").fetch), enabled: api !== null });
}

/** The subscriptions the list leaves out because their own stored row is damaged. */
export function useUnreadableEvents(api: ApiClient | null, target: ContextTarget) {
  return useQuery({ queryKey: [...queryKeys.contextEvents(target.connectionId, target.contextId), "unreadable"], queryFn: ({ signal }) => unreadableEventsUiApiV1ContextsContextIdEventsUnreadableGet(target.contextId, { signal }, requireApiClient(api, "Damaged Context events").fetch), enabled: api !== null });
}

export function useContextEventActivity(api: ApiClient | null, target: ContextTarget, eventId: string | null, { enabled = true, limit }: { enabled?: boolean; limit?: number } = {}) {
  return useQuery({ queryKey: [...queryKeys.contextEvents(target.connectionId, target.contextId), "activity", eventId, limit ?? "all"], queryFn: ({ signal }) => eventActivityUiApiV1ContextsContextIdEventsActivityGet(target.contextId, { event_id: eventId, limit }, { signal }, requireApiClient(api, "Context event activity").fetch), enabled: enabled && api !== null });
}
