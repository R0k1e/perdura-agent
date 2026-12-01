import type { MouseEvent } from "react";
import type { ContextFocus, ContextPage, ContextTarget, WorkHistorySelection } from "@/app/contextTarget";
import { buildWorkspaceSearch } from "@/app/workspaceUrlState";

export const defaultHistory: WorkHistorySelection = { filter: "all", range: "all", workItemId: null, eventId: null };

export function receiptActivityFocus(workItemId: string): Extract<ContextFocus, { kind: "history" }> {
  return { kind: "history", ...defaultHistory, workItemId };
}

export function activityLink(target: ContextTarget, focus: Extract<ContextFocus, { kind: "history" }>, onNavigate: (target: ContextTarget, page: ContextPage, focus: ContextFocus) => void) {
  const href = buildWorkspaceSearch({ center: "work", contextTarget: target, contextPage: "records", contextFocus: focus, searchQuery: "", settingsSection: null, pluginTarget: null });
  return { href, onClick: (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    onNavigate(target, "records", focus);
  } };
}
