import { Grid, Inline } from "@/primitives/StyleUtilities";
import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import type { ApiClient } from "@/infra/platform/apiClient";
import { dashboardContextPluginConfig, dashboardPatchContextPluginConfig, writePluginConfigUiApiV1PluginsNameVersionConfigPost } from "@/generated/ui/client";
import type { ContextPluginConfigPatchRequest, DashboardContextPluginConfigViewOutput, JsonObjectOutput, SecretDecisionRequest } from "@/generated/ui/schemas";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { localizedText, t } from "@/infra/i18n";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";
import { decideSecretAtScope, resolveSecretWriteTarget, type SecretWriteTarget } from "@/domains/settings/secretWrite";
import { parsePluginConfigView, pluginConfigurationQueryKey, pluginCatalogQueryKey, usePluginConfigurationQuery, type PluginConfigViewOutput } from "./pluginRouteQueries";
import { PluginDetailSection } from "./PluginDetailSection";
import { PluginConfigEditor, type PluginConfigDraft, type PluginConfigSaveHandler, type PluginConfigSecretInput } from "./PluginConfigEditor";
import { PluginConfigSaveSlotContext } from "./PluginConfigForm";
import { pluginConfigIdentityKey, pluginConfigEntries, pluginConfigValueOrigin } from "./pluginConfigOrigin";
import { PluginConfigOriginNote } from "./PluginConfigEntry";

type ConfigurationProps = { connectionId: string; name: string; version: string; routeApi: ApiClient; target?: ContextTarget };
type SecretIntent = MutationIntent<{ target: SecretWriteTarget; key: string; request: SecretDecisionRequest }>;
type PendingSecretInputs = {
  target: SecretWriteTarget;
  inputs: readonly PluginConfigSecretInput[];
  completed: number;
  intent: SecretIntent | null;
};

async function writePendingSecrets(routeApi: ApiClient, pending: PendingSecretInputs): Promise<void> {
  while (pending.completed < pending.inputs.length) {
    const input = pending.inputs[pending.completed];
    pending.intent ??= createMutationIntent({ target: pending.target, key: input.key, request: { decision: "bind", value: input.value } });
    const updated = await decideSecretAtScope(routeApi, pending.intent);
    if (pending.target.scope === "context") {
      if (updated === undefined) throw new Error("A Context secret mutation must return its current document");
      const nextTarget = resolveSecretWriteTarget(updated);
      if (nextTarget.scope !== "context" || nextTarget.contextId !== pending.target.contextId) throw new Error("A secret mutation must retain its Context owner");
      pending.target = nextTarget;
    }
    pending.completed += 1;
    pending.intent = null;
  }
}

export function PluginConfigurationSection(props: ConfigurationProps) {
  return props.target === undefined ? <InstancePluginConfiguration {...props} /> : <ContextPluginConfiguration key={JSON.stringify([props.target, props.name])} {...props} target={props.target} />;
}
function InstancePluginConfiguration({ connectionId, name, version, routeApi }: ConfigurationProps) {
  const query = usePluginConfigurationQuery(connectionId, name, version, routeApi);
  const client = useQueryClient();
  const pending = useRef<{ fingerprint: string; secrets: PendingSecretInputs; intent: MutationIntent<{ name: string; version: string; values: JsonObjectOutput }> } | null>(null);
  async function save(draft: PluginConfigDraft, secretInputs: readonly PluginConfigSecretInput[] = []) {
    const fingerprint = JSON.stringify({ draft, secretInputs });
    if (pending.current?.fingerprint !== fingerprint) pending.current = { fingerprint, secrets: { target: { scope: "instance" }, inputs: secretInputs, completed: 0, intent: null }, intent: createMutationIntent({ name, version, values: draft.values }) };
    await writePendingSecrets(routeApi, pending.current.secrets);
    const response = await writePluginConfigUiApiV1PluginsNameVersionConfigPost(name, version, { values: draft.values }, mutationRequestOptions(pending.current.intent), routeApi.fetch);
    parsePluginConfigView(response);
    pending.current = null;
    await Promise.all([client.invalidateQueries({ queryKey: pluginConfigurationQueryKey(connectionId, name, version) }), client.invalidateQueries({ queryKey: pluginCatalogQueryKey(connectionId) })]);
  }
  return <ConfigurationContent name={name} scopeLabel={t("plugins.scope.instance")} routeApi={routeApi} view={query.data} readOnly={query.data?.read_only === true} loading={query.isPending} loadError={query.error} onReload={async () => { await query.refetch(); }} onSave={save} />;
}
function ContextPluginConfiguration({ name, routeApi, target }: ConfigurationProps & { target: ContextTarget }) {
  const client = useQueryClient();
  const query = useQuery({ queryKey: queryKeys.contextPluginConfiguration(target.connectionId, target.contextId, target.inferenceId, name), queryFn: ({ signal }) => dashboardContextPluginConfig(target.contextId, name, { inference_id: target.inferenceId }, { signal }, routeApi.fetch) });
  const [document, setDocument] = useState<DashboardContextPluginConfigViewOutput | null>(null);
  const pending = useRef<{ fingerprint: string; secrets: PendingSecretInputs; intent: MutationIntent<ContextPluginConfigPatchRequest> | null } | null>(null);
  useEffect(() => { if (document === null && query.data !== undefined) setDocument(query.data); }, [document, query.data]);
  async function save(draft: PluginConfigDraft, secretInputs: readonly PluginConfigSecretInput[] = []) {
    if (document === null || document.config.read_only || target.inferenceId !== null) throw new Error("A live editable Context plugin document is required");
    const fingerprint = JSON.stringify({ draft, secretInputs });
    if (pending.current?.fingerprint !== fingerprint) pending.current = { fingerprint, secrets: { target: pending.current?.secrets.target ?? { scope: "context", contextId: target.contextId, revision: document.revision }, inputs: secretInputs, completed: 0, intent: null }, intent: null };
    await writePendingSecrets(routeApi, pending.current.secrets);
    const secretTarget = pending.current.secrets.target;
    if (secretTarget.scope !== "context") throw new Error("A Context configuration requires Context-owned secrets");
    const body: ContextPluginConfigPatchRequest = { expected_revision: secretTarget.revision, values: draft.values, removals: [...draft.removals] };
    pending.current.intent ??= createMutationIntent(body);
    const updated = await dashboardPatchContextPluginConfig(target.contextId, name, body, mutationRequestOptions(pending.current.intent), routeApi.fetch);
    pending.current = null;
    setDocument(updated);
    client.setQueryData(queryKeys.contextPluginConfiguration(target.connectionId, target.contextId, target.inferenceId, name), updated);
    await client.invalidateQueries({ queryKey: queryKeys.contextScope(target.connectionId, target.contextId) });
  }
  return <ConfigurationContent key={document?.revision ?? "loading"} name={name} scopeLabel={document === null ? target.contextId : `${target.contextId} @ ${document.revision}`} routeApi={routeApi} view={document?.config} readOnly={target.inferenceId !== null || document?.config.read_only === true} loading={query.isPending} loadError={query.error} onReload={async () => { const result = await query.refetch(); if (result.data !== undefined) { pending.current = null; setDocument(result.data); } }} onSave={save} />;
}
function ConfigurationContent({ name, scopeLabel, routeApi, view, readOnly, loading, loadError, onReload, onSave }: { name: string; scopeLabel: string; routeApi: ApiClient; view: PluginConfigViewOutput | undefined; readOnly: boolean; loading: boolean; loadError: unknown; onReload: () => Promise<void>; onSave: PluginConfigSaveHandler }) {
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<unknown>(null);
  const [saveSlot, setSaveSlot] = useState<HTMLElement | null>(null);
  async function save(draft: PluginConfigDraft, secretInputs?: readonly PluginConfigSecretInput[]) { setSaving(true); setSaveError(null); try { await onSave(draft, secretInputs); } catch (error) { setSaveError(error); } finally { setSaving(false); } }
  return <PluginDetailSection action={<Inline className="plugin-config-save-slot" ref={setSaveSlot} />} headingId="plugin-owner-settings-heading" title={t("plugins.detail.pluginConfiguration")}>
    {loading ? <LoadingIndicator label={t("plugins.detail.configurationLoading")} /> : null}
    <FailureNote failure={loadError} /><FailureNote context={t("plugins.detail.configurationSaveFailed", { name, scope: scopeLabel })} failure={saveError} />
    {loadError !== null || saveError !== null ? <Button size="sm" onClick={() => { setSaveError(null); void onReload(); }}>{t("personal.reloadConfiguration")}</Button> : null}
    {view?.refused_configuration == null ? null : <RefusedConfiguration refused={view.refused_configuration} />}
    <PluginConfigSaveSlotContext.Provider value={saveSlot}>{view === undefined ? null : readOnly ? <ReadOnlyConfigSummary view={view} /> : <PluginConfigEditor busy={saving} key={`${name}:${view.version}:${view.editor_kind}`} onSave={save} routeApi={routeApi} view={view} />}</PluginConfigSaveSlotContext.Provider>
  </PluginDetailSection>;
}
/** What was saved and why this version does not use it, until it is configured again. */
function RefusedConfiguration({ refused }: { refused: NonNullable<PluginConfigViewOutput["refused_configuration"]> }) {
  return <Grid columns="implicit" gap="normal" className="plugin-refused" role="alert">
    <h4>{t("plugins.detail.configurationRefusedTitle")}</h4>
    <p>{t("plugins.detail.configurationRefusedBody")}</p>
    <p className="plugin-refused-reason"><span>{t("plugins.detail.refusedReason")}</span>{" "}<code>{refused.refusal}</code></p>
    <dl className="plugin-config-summary">{Object.entries(refused.values).map(([field, value]) => <Grid columns="implicit" gap="tight" className="plugin-config-summary-row" key={field}><dt>{field}</dt><dd><span className="field field--readonly">{displayConfigValue(value)}</span></dd></Grid>)}</dl>
  </Grid>;
}
function ReadOnlyConfigSummary({ view }: { view: PluginConfigViewOutput }) {
  const fields = [...view.required, ...view.optional];
  return fields.length === 0 ? <p className="status-note">{t("plugins.detail.noConfigurableFields")}</p> : <Grid columns="implicit" gap="normal" className="plugin-config-summary-block"><dl className="plugin-config-summary">{fields.map((field) => {
    const identityKey = pluginConfigIdentityKey(view, field.name);
    return <Grid columns="implicit" gap="tight" className="plugin-config-summary-row" key={field.name}><dt>{localizedText(field.label)}</dt><dd>{identityKey === null ? <><span className="field field--readonly">{(field.format === "password" ? (field.configured ? t("plugins.detail.storedValuePresent") : "—") : displayConfigValue(new Map(Object.entries(view.values ?? {})).get(field.name) ?? field.default) || "—")}</span><PluginConfigOriginNote origin={pluginConfigValueOrigin(view, field.name, null)} /></> : pluginConfigEntries(view.values, field.name, identityKey).map((entry) => <div key={String(entry[identityKey])}><span className="field field--readonly">{displayConfigValue(entry)}</span><PluginConfigOriginNote origin={pluginConfigValueOrigin(view, field.name, String(entry[identityKey]))} /></div>)}</dd></Grid>;
  })}</dl></Grid>;
}
function displayConfigValue(value: unknown): string { return value == null ? "" : typeof value === "string" ? value : JSON.stringify(value); }
