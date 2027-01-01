import { useRef } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { useWorkDirectoryPreferences } from "@/app/workDirectoryPreferences";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { dashboardWorkspacesArchive, dashboardWorkspacesDelete, dashboardWorkspacesDeleteDamaged, dashboardWorkspacesRestore } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { ApiError } from "@/infra/platform/apiError";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";

type WorkspaceLifecycleRequest = {
  action: "archive" | "restore" | "delete" | "delete-damaged";
  api: ApiClient;
  owner: ContextTarget;
  /** The revision the person saw; an archive or a restore needs it. */
  revision?: number;
  title?: string | null;
  connectionLabel?: string | null;
};
type LifecycleIntent = MutationIntent<{ expected_revision?: number }>;
const intentKey = ({ action, owner }: WorkspaceLifecycleRequest) => JSON.stringify([owner.connectionId, owner.contextId, action]);

/**
 * Every archive, restore and delete of a workspace. An unanswered request is
 * repeated under its own key; a conflict drops that key and reads the workspace
 * again. A delete also forgets the pins of what it removed, and leaves the page
 * of a workspace that no longer exists. `onAccepted` runs before the reads refresh.
 */
export function useWorkspaceLifecycleMutation(onAccepted?: () => void) {
  const client = useQueryClient();
  const { retainBackupReceipt } = useWorkspaceShellStore();
  const { removeDeletedPins } = useWorkDirectoryPreferences();
  const { openPersonalPage } = useWorkspaceNavigation();
  const intents = useRef(new Map<string, LifecycleIntent>());
  return useMutation({
    mutationFn: async (request: WorkspaceLifecycleRequest) => {
      const { action, api, owner: { contextId }, revision } = request;
      const intent = intents.current.get(intentKey(request)) ?? createMutationIntent({ expected_revision: revision });
      intents.current.set(intentKey(request), intent);
      const options = mutationRequestOptions(intent);
      if (action === "delete-damaged") return dashboardWorkspacesDeleteDamaged(contextId, { confirmed_workspace_id: contextId, acknowledge_retained_private_backup: true }, options, api.fetch);
      if (action === "delete") return dashboardWorkspacesDelete(contextId, {}, options, api.fetch);
      if (intent.expected_revision === undefined) throw new Error("A lifecycle action requires its observed revision");
      const body = { expected_revision: intent.expected_revision };
      if (action === "restore") return dashboardWorkspacesRestore(contextId, body, options, api.fetch);
      return dashboardWorkspacesArchive(contextId, body, { wait_for_archived: true }, options, api.fetch);
    },
    onError: async (error, request) => {
      if (!(error instanceof ApiError) || error.status !== 409) return;
      intents.current.delete(intentKey(request));
      await client.invalidateQueries({ queryKey: queryKeys.contextScope(request.owner.connectionId, request.owner.contextId) });
    },
    onSuccess: async (result, request) => {
      const { owner, title = null, connectionLabel = null } = request;
      intents.current.delete(intentKey(request));
      if ("backup_location" in result && typeof result.backup_location === "string") retainBackupReceipt({ owner, title, connectionLabel, location: result.backup_location });
      if ("deleted_context_ids" in result) removeDeletedPins(owner.connectionId, result.deleted_context_ids);
      onAccepted?.();
      await client.invalidateQueries();
      if (!("deleted_context_ids" in result)) return;
      const { activeCenterKind, selectedContextTarget: shown } = useWorkspaceStore.getState();
      if ((activeCenterKind === "work" || activeCenterKind === "app") && shown?.connectionId === owner.connectionId && result.deleted_context_ids.includes(shown.contextId)) {
        openPersonalPage("home");
      }
    },
  });
}
