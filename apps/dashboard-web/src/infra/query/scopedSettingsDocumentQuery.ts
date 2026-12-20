import { useQuery } from "@tanstack/react-query";
import { useAppServices } from "@/app/providers";
import {
  readInstanceScopedSettingsEndpointUiApiV1SettingsInstanceGet,
  readContextScopedSettingsEndpointUiApiV1ContextsContextIdSettingsGet,
  readRunScopedSettingsEndpointUiApiV1ContextsContextIdInferencesRunIdSettingsGet,
} from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import type { ScopedSettingsTarget } from "@/domains/settings/scopedSettingsTarget";
import { queryKeys } from "@/infra/query/keys";

export function scopedSettingsDocumentQueryKey(connectionId: string, target: ScopedSettingsTarget) {
  return queryKeys.scopedSettingsDocument(connectionId, target.scope, target.scope === "context" ? target.contextId : null, target.scope === "context" ? target.runId : null);
}

export function scopedSettingsDocumentQueryOptions(api: ApiClient, connectionId: string, target: ScopedSettingsTarget) {
  return {
    queryKey: scopedSettingsDocumentQueryKey(connectionId, target),
    queryFn: ({ signal }: { signal: AbortSignal }) => {
      if (target.scope === "instance") return readInstanceScopedSettingsEndpointUiApiV1SettingsInstanceGet({ signal }, api.fetch);
      return target.runId === null ? readContextScopedSettingsEndpointUiApiV1ContextsContextIdSettingsGet(target.contextId, { signal }, api.fetch) : readRunScopedSettingsEndpointUiApiV1ContextsContextIdInferencesRunIdSettingsGet(target.contextId, target.runId, { signal }, api.fetch);
    },
  };
}

export function useScopedSettingsDocumentQuery(connectionId: string, target: ScopedSettingsTarget, options?: { api?: ApiClient }) {
  const { api } = useAppServices();
  return useQuery({ ...scopedSettingsDocumentQueryOptions(options?.api ?? api, connectionId, target) });
}
