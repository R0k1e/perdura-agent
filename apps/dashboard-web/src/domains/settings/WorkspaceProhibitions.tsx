import { useQuery } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { useContextTitle } from "@/domains/personal/contextQueries";
import { PermissionSubject } from "@/domains/workbench/PermissionSubject";
import {
  readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet,
  readInferencePermissionsEndpointUiApiV1ContextsContextIdInferencesInferenceIdPermissionsGet,
} from "@/generated/ui/client";
import { t } from "@/infra/i18n/t";
import type { ApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { Grid } from "@/primitives/StyleUtilities";
import { SettingsGroup } from "@/primitives/settingsDisplay";

export function WorkspaceProhibitions({ api, target }: { api: ApiClient; target: ContextTarget }) {
  const { connectionId, contextId, inferenceId } = target;
  const title = useContextTitle();
  function source(owner: string) {
    if (owner === contextId) return t("settings.permissions.localProhibition");
    const name = title(connectionId, owner);
    return t("settings.permissions.inheritedProhibition", {
      workspace: name === t("personal.unknownWorkSource") ? owner : name,
    });
  }

  const query = useQuery({
    queryKey: queryKeys.contextPermissions(connectionId, contextId, inferenceId),
    queryFn: ({ signal }) => inferenceId === null
      ? readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet(contextId, { signal }, api.fetch)
      : readInferencePermissionsEndpointUiApiV1ContextsContextIdInferencesInferenceIdPermissionsGet(contextId, inferenceId, { signal }, api.fetch),
  });

  return (
    <SettingsGroup title={t("settings.permissions.prohibitions")}>
      <ContextQueryView connectionId={connectionId} query={query}>
        {(view) => {
          if (view.context_id !== contextId || view.inference_id !== inferenceId) return <SourceUnavailable />;
          const rules = view.effective_scopes.flatMap((scope) =>
            scope.permissions.rules.filter((rule) => rule.level === "none"),
          );
          if (rules.length === 0) return <p className="status-note">{t("settings.permissions.noProhibitions")}</p>;
          return (
            <Grid as="ul" columns="single" className="permission-allow-list">
              {rules.map((rule) => (
                <li key={rule.id}>
                  <PermissionSubject subject={rule} />
                  <span>{source(rule.owner_context_id)}</span>
                  <span>{t(`personal.permissionLifetimes.${rule.lifetime}`)}</span>
                </li>
              ))}
            </Grid>
          );
        }}
      </ContextQueryView>
    </SettingsGroup>
  );
}
