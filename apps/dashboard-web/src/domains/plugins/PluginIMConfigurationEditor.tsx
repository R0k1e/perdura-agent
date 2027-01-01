import { Cluster, Grid } from "@/primitives/StyleUtilities";
import { QrCode } from "@phosphor-icons/react";
import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  getPluginConfigUiApiV1PluginsNameVersionConfigGet,
  getPluginImContractUiApiV1PluginsNameImContractGet,
  getPluginImSessionEventsUiApiV1PluginsNameImSessionEventsSessionIdGetUrl,
  readImPresenceUiApiV1PluginsImPresenceGet,
  refreshPluginImSessionUiApiV1PluginsNameImSessionsSessionIdRefreshPost,
  startPluginImSessionUiApiV1PluginsNameImSessionsPost,
} from "@/generated/ui/client";
import {
  DashboardIMSetupSessionStatusView,
  type DashboardIMSetupSessionStatusViewOutput,
  type DashboardIMProfileConfigViewOutput,
  type DashboardIMPluginConfigViewOutput,
} from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { localizedText, t } from "@/infra/i18n";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import {
  isTerminalIMSetupSessionState,
  openManagedEventSource,
} from "@/infra/eventSourceLifecycle";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { useAction } from "@/primitives/useAction";
import { Button } from "@/primitives/Button";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { PluginConfigField, PluginConfigForm } from "./PluginConfigForm";
import { PluginIMPresenceCard } from "./PluginIMPresenceCard";
import type { PluginConfigSaveHandler } from "./PluginConfigEditor";
import { PluginAncestorEntries, usePluginConfigEntries } from "./PluginConfigEntry";
import { pluginConfigEntries } from "./pluginConfigOrigin";
import { CARD_QR_COLORS, useQrImage } from "@/primitives/useQrImage";

const SETUP_QR = { color: CARD_QR_COLORS, width: 220 };
const IM_PROFILES_FIELD = "profiles";
const IM_PROFILE_IDENTITY = "name";
const IM_SETUP_OWNER = { owner_id: "instance", scope: "instance" as const };
// How often the connection card rereads what each live connection last heard.
const IM_PRESENCE_REFRESH_MS = 5000;

export function PluginIMConfigurationEditor({
  busy,
  onSave,
  routeApi,
  view,
}: {
  busy: boolean;
  onSave: PluginConfigSaveHandler;
  routeApi: ApiClient;
  view: DashboardIMPluginConfigViewOutput;
}) {
  const list = usePluginConfigEntries<DashboardIMProfileConfigViewOutput>(view, IM_PROFILES_FIELD, view.values.profiles);
  const { entries: profiles, setEntries: setProfiles, update: updateProfile } = list;
  const contractQuery = useQuery({
    queryKey: ["plugins", "im-contract", routeApi.rootUrl(), view.name],
    queryFn: ({ signal }) => getPluginImContractUiApiV1PluginsNameImContractGet(view.name, { signal }, routeApi.fetch),
  });
  const contract = contractQuery.data ?? null;
  const presenceQuery = useQuery({
    queryKey: ["plugins", "im-presence", routeApi.rootUrl()],
    queryFn: ({ signal }) => readImPresenceUiApiV1PluginsImPresenceGet({ signal }, routeApi.fetch),
    refetchInterval: IM_PRESENCE_REFRESH_MS,
  });
  const presence = presenceQuery.isError ? [] : presenceQuery.data ?? [];
  const [session, setSession] = useState<DashboardIMSetupSessionStatusViewOutput | null>(null);
  const [sessionProfileName, setSessionProfileName] = useState<string | null>(null);
  const [sessionSubscriptionRevision, setSessionSubscriptionRevision] = useState(0);
  const { busy: sessionBusy, failure, run, setFailure: setError } = useAction();
  const { image: qrImage, failure: qrFailure } = useQrImage(session?.qr_content ?? "", SETUP_QR);
  const error = failure ?? contractQuery.error ?? qrFailure;

  useEffect(() => {
    if (session?.session_id === undefined || session.session_id === "") {
      return;
    }
    const stream = openManagedEventSource({
      api: routeApi,
      url: routeApi.url(
        getPluginImSessionEventsUiApiV1PluginsNameImSessionEventsSessionIdGetUrl(
          view.name,
          session.session_id,
        ),
      ),
      eventNames: ["message"],
      onMessage: (event) => {
        try {
          const nextSession = DashboardIMSetupSessionStatusView.parse(
            JSON.parse(event.data),
          );
          setSession(nextSession);
          return isTerminalIMSetupSessionState(nextSession.state);
        } catch (reason) {
          setError(reason);
          return false;
        }
      },
      onError: (opened) => {
        if (!opened) {
          setError(t("plugins.detail.imSessionStreamFailed", { name: view.name }));
        }
      },
    });
    return stream.close;
  }, [routeApi, session?.session_id, sessionSubscriptionRevision, view.name]);

  useEffect(() => {
    if (session?.state !== "completed" || contract === null || sessionProfileName === null) return;
    let cancelled = false;
    void getPluginConfigUiApiV1PluginsNameVersionConfigGet(view.name, view.version, undefined, routeApi.fetch)
      .then((saved) => {
        if (cancelled || saved.editor_kind !== "im") return;
        const stored = pluginConfigEntries(saved.local_values, IM_PROFILES_FIELD, IM_PROFILE_IDENTITY)
          .find(entry => entry.name === sessionProfileName) as unknown as DashboardIMProfileConfigViewOutput | undefined;
        if (stored === undefined) return;
        const systemFields = new Set(contract.fields.filter(field => field.system_written).map(field => field.key));
        setProfiles(current => current.map(profile => profile.name !== sessionProfileName ? profile : {
          ...profile,
          ...stored,
          enabled: profile.enabled,
          fields: { ...Object.fromEntries(Object.entries(profile.fields ?? {}).filter(([key]) => !systemFields.has(key))), ...Object.fromEntries(Object.entries(stored.fields ?? {}).filter(([key]) => systemFields.has(key))) },
          secret_refs: { ...Object.fromEntries(Object.entries(profile.secret_refs ?? {}).filter(([key]) => !systemFields.has(key))), ...stored.secret_refs },
        }));
      })
      .catch((reason: unknown) => { if (!cancelled) setError(reason); });
    return () => { cancelled = true; };
  }, [contract, routeApi.fetch, session?.state, sessionProfileName, view.name, view.version]);

  async function startSession(
    profile: DashboardIMProfileConfigViewOutput,
    forceNewLogin: boolean,
  ): Promise<void> {
    if (contract === null) {
      return;
    }
    await run(async () => {
      const nextSession = await startPluginImSessionUiApiV1PluginsNameImSessionsPost(
        view.name,
        {
          fields: profile.fields ?? {},
          force_new_login: forceNewLogin,
          name: profile.name,
          owner: IM_SETUP_OWNER,
          platform: contract.platform,
        },
        mutationRequestOptions(createMutationIntent({
          pluginName: view.name,
          profileName: profile.name,
        })),
        routeApi.fetch,
      );
      setSessionProfileName(profile.name);
      setSession(nextSession);
      setSessionSubscriptionRevision((current) => current + 1);
    });
  }

  async function refreshSession(): Promise<void> {
    if (session?.session_id === undefined || session.session_id === "") {
      return;
    }
    await run(async () => {
      const refreshedSession = await refreshPluginImSessionUiApiV1PluginsNameImSessionsSessionIdRefreshPost(
        view.name,
        session.session_id,
        mutationRequestOptions(createMutationIntent({
          pluginName: view.name,
          sessionId: session.session_id,
        })),
        routeApi.fetch,
      );
      setSession(refreshedSession);
      setSessionSubscriptionRevision((current) => current + 1);
    });
  }

  return (
    <PluginConfigForm
      busy={busy}
      editorKind="im"
      hasFields
      onSubmit={() => onSave(list.draft)}
    >
      {contract === null && error === null ? <p className="status-note">{t("plugins.detail.loadingIMContract")}</p> : null}
      <FailureNote failure={error} />
      {list.empty ? (
        <Grid columns="implicit" gap="normal" className="plugin-detail-inline-state">
          <p className="status-note">{t("plugins.detail.noIMProfiles")}</p>
          <Button
            onClick={() => setProfiles([{
              enabled: false,
              fields: {},
              name: "main",
              secret_refs: {},
            }])}
            size="sm"
            type="button"
            variant="secondary"
          >
            {t("plugins.detail.addIMProfile")}
          </Button>
        </Grid>
      ) : null}
      {profiles.map((profile, index) => (
        <Grid as="fieldset" columns="implicit" gap="normal"
          className="plugin-config-group"
          data-config-entry={profile.name}
          data-config-entry-origin="local"
          key={profile.name}
        >
          <legend>{contract?.display_name ?? profile.name}</legend>
          <Cluster as="label" wrap="nowrap" gap="tight" className="perdura-text-metadata plugin-config-check">
            <CheckboxControl
              checked={profile.enabled}
              onChange={({ target: { checked } }) => updateProfile(index, (current) => ({ ...current, enabled: checked }))}
            />
            <span>{t("plugins.detail.useConnection")}</span>
          </Cluster>
          {contract?.setup_mode === "qr" ? <p className="status-note plugin-im-login-summary" role="status">
            {profile.account_identity == null
              ? t("plugins.detail.connectionNotLoggedIn")
              : t("plugins.detail.connectionLoggedIn", { account: profile.account_identity.principal })}
          </p> : null}
          {(() => {
            const fields = (contract?.fields ?? []).filter(field => !field.system_written);
            const renderField = (field: NonNullable<typeof contract>["fields"][number]) => (
              <PluginConfigField key={field.key} label={`${localizedText(field.label)}${field.required ? ` (${t("plugins.detail.requiredField")})` : ""}`}>
                <input
                  className="field"
                  onChange={({ target: { value } }) => updateProfile(index, (current) => ({ ...current, fields: { ...current.fields, [field.key]: value } }))}
                  placeholder={profile.secret_refs?.[field.key] ? t("plugins.detail.storedValuePresent") : ""}
                  required={field.required && profile.secret_refs?.[field.key] === undefined}
                  type={field.secret ? "password" : "text"}
                  value={profile.fields?.[field.key] ?? ""}
                />
                {localizedText(field.helper) === "" ? null : <small>{localizedText(field.helper)}</small>}
                {localizedText(field.validation_hint) === "" ? null : <small>{localizedText(field.validation_hint)}</small>}
              </PluginConfigField>
            );
            return <>
              {fields.filter(field => !field.advanced).map(renderField)}
              {fields.some(field => field.advanced) ? <DisclosurePanel summary={t("plugins.detail.connectionAdvanced")}>
                {fields.filter(field => field.advanced).map(renderField)}
              </DisclosurePanel> : null}
            </>;
          })()}
          {(() => {
            const live = presence.find((row) => row.platform === contract?.platform && row.name === profile.name);
            return live === undefined ? null : <PluginIMPresenceCard presence={live} />;
          })()}
          {contract?.setup_mode === "qr" ? (
            <Grid columns="implicit" gap="normal" className="plugin-im-session">
              <Button
                disabled={sessionBusy}
                onClick={() => void startSession(profile, false)}
                size="sm"
                type="button"
              >
                <QrCode aria-hidden="true" size={16} />
                {t(sessionBusy ? "plugins.detail.startingQrLogin" : "plugins.detail.startQrLogin")}
              </Button>
              {sessionProfileName !== profile.name || qrImage === "" ? null : (
                <img alt={t("plugins.detail.loginQrAlt", { name: contract.display_name })} src={qrImage} />
              )}
              {session === null || sessionProfileName !== profile.name ? null : (
                <div>
                  <strong>{t(`plugins.imSessionState.${session.state}`)}</strong>
                  <p>{session.message}</p>
                  {session.state === "expired" ? (
                    <Button
                      disabled={sessionBusy}
                      onClick={() => void refreshSession()}
                      size="sm"
                      type="button"
                    >
                      {t("plugins.detail.refreshQr")}
                    </Button>
                  ) : null}
                </div>
              )}
            </Grid>
          ) : null}
        </Grid>
      ))}
      <PluginAncestorEntries
        list={list}
        summary={(profile) => t("plugins.detail.imInheritedSummary", { state: t(profile.enabled ? "plugins.detail.enabled" : "plugins.detail.disabled") })}
      />
    </PluginConfigForm>
  );
}
