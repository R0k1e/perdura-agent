import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";
import {
  dashboardWorkspacesArchive,
  dashboardWorkspacesDelete,
  dashboardWorkspacesRestore,
} from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import {
  createMutationIntent,
  mutationRequestOptions,
} from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";

export type WorkspaceLifecycleAction = "archive" | "restore" | "delete";

export type WorkspaceLifecycleInput =
  | { action: "archive"; workspaceId: string; revision: number }
  | { action: "restore"; workspaceId: string; revision: number }
  | { action: "delete"; workspaceId: string };

type Intent = Readonly<{ idempotencyKey: string }>;

export function useWorkspaceLifecycleMutation(api: ApiClient | null, connectionId: string) {
  const queryClient = useQueryClient();
  const intents = useRef(new Map<string, Intent>());
  const intentFor = (action: WorkspaceLifecycleAction, workspaceId: string): Intent => {
    const key = JSON.stringify([action, connectionId, workspaceId]);
    const intent = intents.current.get(key) ?? createMutationIntent({});
    intents.current.set(key, intent);
    return intent;
  };
  return useMutation({
    mutationFn: async (input: WorkspaceLifecycleInput) => {
      if (api === null) {
        throw new Error("workspace lifecycle mutation requires an API client");
      }
      const options = mutationRequestOptions(intentFor(input.action, input.workspaceId));
      if (input.action === "archive") {
        await dashboardWorkspacesArchive(
          input.workspaceId,
          { expected_revision: input.revision },
          { wait_for_archived: true },
          options,
          api.fetch,
        );
      } else if (input.action === "restore") {
        await dashboardWorkspacesRestore(
          input.workspaceId,
          { expected_revision: input.revision },
          options,
          api.fetch,
        );
      } else {
        await dashboardWorkspacesDelete(input.workspaceId, {}, options, api.fetch);
      }
      return input;
    },
    onSuccess: async (input) => {
      intents.current.delete(JSON.stringify([input.action, connectionId, input.workspaceId]));
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.contextScope(connectionId, input.workspaceId) }),
        queryClient.invalidateQueries({ queryKey: queryKeys.contextDirectory(connectionId) }),
        queryClient.invalidateQueries({ queryKey: queryKeys.observabilityContext(connectionId, input.workspaceId) }),
      ]);
    },
  });
}
