import type { ActivityItem } from "./activityLine";
import { finalStops } from "./jobRecord";

export type RunReturn = Extract<ActivityItem, { kind: "inference_returned" }>;

export function isConversationReply(item: ActivityItem): boolean {
  return item.kind === "inference_returned" && item.trigger === "message" && !item.produced;
}

function objectKey(item: ActivityItem, stops: ReadonlySet<ActivityItem>): string | null {
  switch (item.kind) {
    case "inference_returned": return isConversationReply(item) ? null : `inference:${item.inference_id}`;
    // A CodeRun the execution went on from is not a failure: only the CodeRun it finally stopped on qualifies.
    case "code_run_outcome": return stops.has(item) ? `inference:${item.inference_id}` : null;
    case "result_submission": return `result:${item.result?.series_id ?? item.detail.result_id}`;
    case "interaction_request": return `request:${item.message_id}`;
    case "interaction_response": return `request:${item.request_message_id ?? item.message_id}`;
    case "work_change":
      return item.message_name === "work.completed" || item.message_name === "work.cancelled"
        ? `plan:${item.work_item_ids[0] ?? item.message_id}`
        : null;
    default: return null;
  }
}

/** Take the newest five qualifying facts of a period, collapsing adjacent facts for the same object. */
export function recentActivity(items: readonly ActivityItem[], stoppedRunOf: (contextId: string) => string | null): ActivityItem[] {
  const stops = finalStops(items, stoppedRunOf);
  const rows: ActivityItem[] = [];
  let previous = "";
  const newest = [...items].sort((left, right) => right.recorded_at - left.recorded_at || right.source_seq - left.source_seq || (right.source_subposition ?? 0) - (left.source_subposition ?? 0));
  for (const item of newest) {
    const object = objectKey(item, stops);
    if (object === null) continue;
    const key = JSON.stringify([item.context_id, object]);
    if (key === previous) continue;
    rows.push(item);
    if (rows.length === 5) break;
    previous = key;
  }
  return rows;
}
