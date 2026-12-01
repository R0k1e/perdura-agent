import { useMemo, useState, useSyncExternalStore, type SetStateAction } from "react";
import type { ApprovalResponseOutput } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";

export type InteractionResponseDraft = {
  comment: string;
  choice: ApprovalResponseOutput["decision"];
  values: Record<string, string>;
  selectedValues: string[];
  customText: string;
};

type DraftCell = { value: InteractionResponseDraft; listeners: Set<() => void> };
const owners = new WeakMap<ApiClient, { identity: number; drafts: Map<string, DraftCell> }>();
let nextOwnerIdentity = 0;
function responseOwner(api: ApiClient) {
  const existing = owners.get(api);
  if (existing !== undefined) return existing;
  const created = { identity: nextOwnerIdentity++, drafts: new Map<string, DraftCell>() };
  owners.set(api, created);
  return created;
}
export function interactionResponseIdentity(api: ApiClient, key: string) {
  return JSON.stringify([responseOwner(api).identity, key]);
}
export const responseDraftKey = (contextId: string, channelId: string, messageId: string) => JSON.stringify([contextId, channelId, messageId]);

export function clearInteractionResponseDraft(api: ApiClient, key: string) {
  owners.get(api)?.drafts.delete(key);
}

export function useInteractionResponseDraft(api: ApiClient, key: string, initial: InteractionResponseDraft, retain: boolean) {
  const [initialDraft] = useState(initial);
  const [local, setLocal] = useState(initialDraft);
  const cell = useMemo(() => {
    if (!retain) return { value: initialDraft, listeners: new Set<() => void>() };
    const owned = responseOwner(api).drafts;
    const existing = owned.get(key);
    if (existing !== undefined) return existing;
    const created = { value: initialDraft, listeners: new Set<() => void>() };
    owned.set(key, created);
    return created;
  }, [api, key, retain, initialDraft]);
  const value = useSyncExternalStore(listener => { cell.listeners.add(listener); return () => { cell.listeners.delete(listener); }; }, () => cell.value, () => cell.value);
  const update = (action: SetStateAction<InteractionResponseDraft>) => {
    if (!retain) { setLocal(action); return; }
    cell.value = typeof action === "function" ? action(cell.value) : action;
    cell.listeners.forEach(listener => listener());
  };
  return [retain ? value : local, update] as const;
}

export function emptyInteractionResponseDraft(): InteractionResponseDraft {
  return { comment: "", choice: "approve", values: {}, selectedValues: [], customText: "" };
}
