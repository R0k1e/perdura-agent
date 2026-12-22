import { Cluster, Inline, Text } from "@/primitives/StyleUtilities";
import { PuzzlePiece } from "@phosphor-icons/react";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useConnectionApi } from "@/app/useConnectionApi";
import { dashboardContextPlugins, dashboardPatchContextPluginBinding } from "@/generated/ui/client";
import type { ContextPluginBindingRequest, DashboardContextPluginListViewOutput, DashboardPluginCatalogViewOutput } from "@/generated/ui/schemas";
import { queryKeys } from "@/infra/query/keys";
import { requireApiClient, type ApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { Button } from "@/primitives/Button";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { Select } from "@/primitives/Select";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { usePluginCatalogQuery } from "./pluginRouteQueries";
import { PluginConfigurationSection } from "./PluginConfigurationSection";
import { PluginDependencySection } from "./PluginDependencySection";
import { PluginSettingsBrowser } from "./PluginSettingsBrowser";
import { PluginCatalogList } from "./PluginCatalogList";
import { PluginCapabilitiesSection } from "./PluginCapabilitiesSection";
import { PluginDetailHeader } from "./PluginDetailPane";
import { CorePluginLabel } from "./CorePluginLabel";

type BindingIntent = MutationIntent<{ name: string; body: ContextPluginBindingRequest }>;
export function ContextPluginSettingsRoute({ target }: { target: ContextTarget }) {
  return <ContextPluginDocument key={JSON.stringify(target)} target={target} />;
}
function ContextPluginDocument({ target }: { target: ContextTarget }) {
  const { api } = useConnectionApi(target.connectionId);
  const query = useQuery({ queryKey: queryKeys.contextPlugins(target.connectionId, target.contextId, target.inferenceId), queryFn: ({ signal }) => dashboardContextPlugins(target.contextId, { inference_id: target.inferenceId }, { signal }, requireApiClient(api, "contextPlugins").fetch), enabled: api !== null });
  if (api === null) return <SourceUnavailable />;
  return <ContextQueryView connectionId={target.connectionId} query={query}>{(document) => <ContextPluginBindings target={target} api={api} document={document} />}</ContextQueryView>;
}
function ContextPluginBindings({ target, api, document }: { target: ContextTarget; api: ApiClient; document: DashboardContextPluginListViewOutput }) {
  const catalog = usePluginCatalogQuery(target.connectionId, api);
  const client = useQueryClient();
  const { openCenter } = useWorkspaceNavigation();
  const { activeConnection } = useClientConnectionState();
  const [selected, setSelected] = useState<string | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);
  const [pendingSwitch, setPendingSwitch] = useState<BindingIntent | null>(null);
  const mutation = useMutation({ mutationFn: (intent: BindingIntent) => dashboardPatchContextPluginBinding(target.contextId, intent.name, intent.body, mutationRequestOptions(intent), api.fetch), onSuccess: async (updated) => { client.setQueryData(queryKeys.contextPlugins(target.connectionId, target.contextId, target.inferenceId), updated); await client.invalidateQueries({ queryKey: queryKeys.contextScope(target.connectionId, target.contextId) }); } });
  const readOnly = target.inferenceId !== null || document.read_only;
  function decide(name: string, decision: ContextPluginBindingRequest["decision"], version?: string) {
    if (readOnly) return;
    const intent = createMutationIntent({ name, body: { expected_revision: document.revision, decision, ...(version === undefined ? {} : { version }) } });
    // Switching a version this workspace bound clears its saved configuration,
    // so it asks first; turning a plugin on or off here does not.
    const local = document.bindings.find((item) => item.name === name)?.local_binding;
    if (decision === "bind" && local != null && local.version !== version) setPendingSwitch(intent);
    else mutation.mutate(intent);
  }
  return <ContextQueryView connectionId={target.connectionId} query={catalog}>{(packages) => <>
    <PluginSettingsBrowser scope={target.inferenceId === null ? "context" : "run"} detailOpen={detailOpen} toolbar={<>
      <FailureNote failure={mutation.error} />
      {mutation.isError && mutation.variables !== undefined ? <Button onClick={() => mutation.mutate(mutation.variables)}>{t("personal.retry")}</Button> : null}
      </>} list={packages.packages.length === 0 && document.bindings.length === 0 ? <SurfaceEmptyState icon={<PuzzlePiece aria-hidden="true" size={20} />} title={t("plugins.settings.noneAvailable")} body={t("plugins.settings.noneAvailableHelp")} action={!readOnly && activeConnection?.id === target.connectionId ? <Button size="sm" onClick={() => openCenter("settings", "push", { settingsSection: "plugins", pluginTarget: null })}>{t("plugins.settings.browseCatalog")}</Button> : undefined} /> : <PluginCatalogList families={packages.packages} versionLabel={(name) => { const binding = document.bindings.find((item) => item.name === name); return binding?.disabled ? t("plugins.externalImport.disabled") : binding?.binding == null ? t("plugins.settings.notBound") : t("plugins.settings.boundVersion", { version: binding.binding.version }); }} unavailableNames={document.bindings.filter((binding) => !packages.packages.some((family) => family.name === binding.name)).map((binding) => binding.name)} selectedName={selected ?? packages.packages[0]?.name ?? document.bindings[0]?.name ?? null} onSelect={(name) => { setSelected(name); setDetailOpen(true); }} />} detail={<>
      {detailOpen ? <>
        <FailureNote failure={mutation.error} />
        {mutation.isError && mutation.variables !== undefined ? <Button onClick={() => mutation.mutate(mutation.variables)}>{t("personal.retry")}</Button> : null}
      </> : null}
      <ContextPluginSelection name={selected ?? packages.packages[0]?.name ?? document.bindings[0]?.name ?? null} target={target} api={api} document={document} catalog={packages} readOnly={readOnly} busy={mutation.isPending} onDecide={decide} onBack={() => { setDetailOpen(false); queueMicrotask(() => { [...window.document.querySelectorAll<HTMLButtonElement>(".plugin-catalog-row")].find((row) => row.dataset.pluginName === selected)?.focus(); }); }} />
      </>} />
    <ConfirmDialog open={pendingSwitch !== null} title={t("plugins.detail.switchVersionTitle")} detail={t("plugins.detail.switchVersionDetail", { scope: target.contextId, from: document.bindings.find((item) => item.name === pendingSwitch?.name)?.binding?.version ?? "", to: pendingSwitch?.body.version ?? "" })} confirmLabel={t("plugins.detail.switchVersionConfirm")} working={mutation.isPending} onCancel={() => setPendingSwitch(null)} onConfirm={() => { if (pendingSwitch !== null) { mutation.mutate(pendingSwitch); setPendingSwitch(null); } }} />
  </>}</ContextQueryView>;
}
type WorkspacePluginState = "enabled" | "inheritedGlobal" | "inheritedParent" | "disabled" | "notEnabled";

const WORKSPACE_PLUGIN_STATE_LABEL = {
  enabled: "plugins.detail.stateEnabled",
  inheritedGlobal: "plugins.detail.stateInheritedGlobal",
  inheritedParent: "plugins.detail.stateInheritedParent",
  disabled: "plugins.detail.stateDisabled",
  notEnabled: "plugins.detail.stateNotEnabled",
} as const satisfies Record<WorkspacePluginState, TranslationKey>;

function workspacePluginState(declaration: DashboardContextPluginListViewOutput["bindings"][number] | undefined, document: DashboardContextPluginListViewOutput): WorkspacePluginState {
  if (declaration === undefined) return "notEnabled";
  if (declaration.disabled) return "disabled";
  if (declaration.binding == null) return "notEnabled";
  if (declaration.local_binding != null) return "enabled";
  return declaration.origin.context_id === document.lineage[0]?.context_id ? "inheritedGlobal" : "inheritedParent";
}

function ContextPluginSelection({ name, target, api, document, catalog, readOnly, busy, onDecide, onBack }: { name: string | null; target: ContextTarget; api: ApiClient; document: DashboardContextPluginListViewOutput; catalog: DashboardPluginCatalogViewOutput; readOnly: boolean; busy: boolean; onDecide: (name: string, decision: ContextPluginBindingRequest["decision"], version?: string) => void; onBack: () => void }) {
  if (name === null) return <p className="status-note">{t("plugins.settings.noneAvailable")}</p>;
  const declaration = document.bindings.find((item) => item.name === name);
  const family = catalog.packages.find((item) => item.name === name);
  const boundVersion = declaration?.binding?.version ?? null;
  const shownVersion = family?.versions.find((version) => version.version === boundVersion) ?? family?.versions.find((version) => version.version === family.latest_version) ?? null;
  const state = workspacePluginState(declaration, document);
  const on = state === "enabled" || state === "inheritedGlobal" || state === "inheritedParent";
  const releasable = declaration?.local_binding != null || (declaration?.disabled === true && declaration.origin.context_id === target.contextId);
  return <article className="plugin-detail-pane" aria-labelledby="plugin-detail-heading">
    <PluginDetailHeader name={name} onBack={onBack} version={shownVersion} state={<Cluster className="plugin-state-row">
      {shownVersion?.core === true ? <CorePluginLabel /> : readOnly ? <Text as="p" role="prose" tone="loud" className="plugin-effective-state">{t(WORKSPACE_PLUGIN_STATE_LABEL[state])}</Text> : <Inline as="label" align="center" gap="normal" className="plugin-state-toggle">
        <CheckboxControl aria-label={t("plugins.detail.useInWorkspace", { name })} checked={on} disabled={busy || (!on && shownVersion === null)} onChange={() => { if (on) onDecide(name, "disable"); else if (shownVersion !== null) onDecide(name, "bind", shownVersion.version); }} role="switch" />
        <Text role="prose" tone="loud" className="plugin-effective-state">{t(WORKSPACE_PLUGIN_STATE_LABEL[state])}</Text>
      </Inline>}
      {readOnly || family === undefined ? null : <Select label={t("plugins.detail.versionColumn")} placeholder={t("personal.choosePluginVersion")} emptyOptionsMessage={t("plugins.catalog.empty")} value={boundVersion} disabled={busy} options={family.versions.map((version) => ({ value: version.version, label: version.version }))} onChange={(version) => { if (version !== null && version !== boundVersion) onDecide(name, "bind", version); }} />}
      {readOnly || !releasable ? null : <Button variant="secondary" size="sm" disabled={busy} onClick={() => onDecide(name, "release")}>{t("personal.inheritPlugin")}</Button>}
    </Cluster>} />
    {readOnly || shownVersion === null ? null : <PluginDependencySection key={`${name}@${shownVersion.version}`} connectionId={target.connectionId} name={name} routeApi={api} version={shownVersion.version} />}
    {declaration?.binding == null ? null : <PluginConfigurationSection target={target} routeApi={api} connectionId={target.connectionId} name={name} version={declaration.binding.version} />}
    {shownVersion === null ? null : <PluginCapabilitiesSection connectionId={target.connectionId} name={name} routeApi={api} surfaces={shownVersion.surfaces} version={shownVersion.version} />}
  </article>;
}
