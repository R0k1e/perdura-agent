import { dashboardChannelsSend } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { mutationRequestOptions } from "@/infra/platform/mutationIntent";

export function sendChannelMessage(api: ApiClient, owner: { contextId: string; channelId: string }, body: Parameters<typeof dashboardChannelsSend>[2], intent: { idempotencyKey: string }) {
  return dashboardChannelsSend(owner.contextId, owner.channelId, body, mutationRequestOptions(intent), api.fetch);
}
