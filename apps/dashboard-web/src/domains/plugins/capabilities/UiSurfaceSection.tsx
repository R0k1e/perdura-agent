import { Browsers } from "@phosphor-icons/react";
import { useState } from "react";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useContextApplicationsQuery, useContextDirectoryQuery } from "@/domains/personal/contextQueries";
import { ContextQueryView } from "@/domains/personal/ContextQueryView";
import { Select } from "@/primitives/Select";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n";
import type { ApiClient } from "@/infra/platform/apiClient";
import { CapabilityFact, CapabilityNote, SurfaceSection, SurfaceUnavailable } from "./CapabilityShapes";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";

export function UiSurfaceSection({ connectionId, detail, name, routeApi, version }: PluginSurfaceSectionProps) {
  const ui = detail.ui;
  return <SurfaceSection count={ui == null ? null : 1} icon={<Browsers aria-hidden="true" size={16} />} surface="ui">
    {ui == null ? <SurfaceUnavailable surface="ui" /> : <>
      <CapabilityFact name={<code>{ui.path}</code>} value={t("plugins.detail.uiIsApp")} />
      <CapabilityNote>{t("plugins.detail.uiWorkOwnerHelp")}</CapabilityNote>
      <PluginWorkApplications api={routeApi} connectionId={connectionId} name={name} version={version} />
    </>}
  </SurfaceSection>;
}

function PluginWorkApplications({ api, connectionId, name, version }: { api: ApiClient; connectionId: string; name: string; version: string }) {
  const directory = useContextDirectoryQuery(api, connectionId);
  const [contextId, setContextId] = useState<string | null>(null);
  const target = contextId === null ? null : { connectionId, contextId, inferenceId: null };
  const applications = useContextApplicationsQuery(api, target);
  const { openContext } = useWorkspaceNavigation();
  return <ContextQueryView connectionId={connectionId} query={directory}>{(contexts) => <>
    <Select value={contextId} options={contexts.items.map((context) => ({ value: context.context_id, label: context.title ?? context.context_id }))} onChange={setContextId} label={t("plugins.detail.uiChooseWork")} placeholder={t("plugins.detail.uiChooseWork")} emptyOptionsMessage={t("personal.noWork")} />
    {target === null ? null : <ContextQueryView connectionId={connectionId} query={applications}>{(projection) => {
      const matching = projection.items.filter((application) => application.plugin_name === name && application.plugin_version === version);
      return matching.length === 0 ? <p>{t("plugins.detail.uiNoWorkApplication")}</p> : matching.map((application) => <div key={application.id}>
        {application.unavailable_reason === null ? null : <p role="status">{application.unavailable_reason}</p>}
        <Button variant="secondary" disabled={application.unavailable_reason !== null} onClick={() => openContext({ connectionId, contextId: application.context_id, inferenceId: application.inference_id }, "applications", { kind: "application", applicationId: application.id })}>{application.title}</Button>
      </div>);
    }}</ContextQueryView>}
  </>}</ContextQueryView>;
}
