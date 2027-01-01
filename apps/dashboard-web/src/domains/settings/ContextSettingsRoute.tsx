import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { t } from "@/infra/i18n/t";
import { SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { ResourceAccess } from "@/domains/resources/ResourceAccess";
import { SettingsDocumentSurface } from "./SettingsRouteView";
import { WorkspaceProhibitions } from "./WorkspaceProhibitions";

export function ContextSettingsRoute({ target }: { target: ContextTarget }) {
  const { api } = useConnectionApi(target.connectionId);
  if (api === null) return <SourceUnavailable />;
  return (
    <SettingsDocumentSurface
      api={api}
      connectionId={target.connectionId}
      target={{ scope: "context", contextId: target.contextId, inferenceId: target.inferenceId }}
      contextConfiguration={(
        <>
          {target.inferenceId === null
            ? <ResourceAccess target={target} resource={{ kind: "memory" }} />
            : <p role="status">{t("personal.frozenConfiguration")}</p>}
          <WorkspaceProhibitions api={api} target={target} />
        </>
      )}
    />
  );
}
