import type { QueryClient } from "@tanstack/react-query";
import type { ApiClient } from "@/infra/platform/apiClient";
import { setupCompleteUiApiV1SetupCompletePost } from "@/generated/ui/client";
import type { SetupCompletionRequest } from "@/generated/ui/schemas";
import { queryKeys } from "@/infra/query/keys";
import {
  mutationRequestOptions,
  type MutationIntent,
} from "@/infra/platform/mutationIntent";

export function completeSetupMutationOptions(args: {
  api: ApiClient;
  queryClient: QueryClient;
  connectionId: string;
}) {
  return {
    // With models, as a connect sends them, the server tests their default once,
    // saves them only if it passes, then completes; without, it verifies the saved default.
    mutationFn: async (
      intent: MutationIntent<SetupCompletionRequest>,
    ) => setupCompleteUiApiV1SetupCompletePost(
        intent.models === undefined || intent.models === null ? null : { models: intent.models },
        mutationRequestOptions(intent),
        args.api.fetch,
      ),
    onSuccess: async () => {
      await Promise.all([
        args.queryClient.invalidateQueries({ queryKey: queryKeys.setupStatus(args.connectionId) }),
        args.queryClient.invalidateQueries({ queryKey: queryKeys.setupConfig(args.connectionId) }),
        args.queryClient.invalidateQueries({ queryKey: queryKeys.scopedSettings(args.connectionId) }),
      ]);
    },
  };
}
