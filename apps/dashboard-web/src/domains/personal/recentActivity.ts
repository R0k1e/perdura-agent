import type { ActivityItem } from "./activityLine";

export type RunReturn = Extract<ActivityItem, { kind: "inference_returned" }>;

export function isConversationReply(item: ActivityItem): boolean {
  return item.kind === "inference_returned" && item.trigger === "message" && !item.produced;
}
