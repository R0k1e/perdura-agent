import { Cluster, Grid, Text } from "@/primitives/StyleUtilities";
import { QrCode } from "@phosphor-icons/react";
import { useEffect, useState } from "react";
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
  type DashboardIMSetupContractViewOutput,
  type DashboardIMSetupSessionStatusViewOutput,
  type DashboardIMProfileConfigViewOutput,
  type DashboardIMPresenceViewOutput,
  type DashboardIMPluginConfigViewOutput,
  type JsonObjectOutput,
  type PluginConfigEntryRemovalOutput,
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
import { Button } from "@/primitives/Button";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { PluginConfigForm } from "./PluginConfigForm";
import { PluginIMPresenceCard } from "./PluginIMPresenceCard";
import type { PluginConfigSaveHandler } from "./PluginConfigEditor";
import { pluginConfigDraftView } from "./PluginConfigEditor";
import {
  PluginInheritedConfigEntry,
  PluginRemovedConfigEntry,
} from "./PluginConfigEntry";
import {
  pluginConfigEntries,
  pluginConfigEntryGroups,
  pluginConfigWithField,
} from "./pluginConfigOrigin";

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
  // The editor holds this scope's own connections. What reaches it from an
  // ancestor is rendered beside them and is not part of what it writes back.
  const [profiles, setProfiles] = useState<readonly DashboardIMProfileConfigViewOutput[]>(
    () => pluginConfigEntries(
      view.local_values,
      IM_PROFILES_FIELD,
      IM_PROFILE_IDENTITY,
    ).map((entry) => entry as unknown as DashboardIMProfileConfigViewOutput),
  );
  const [removals, setRemovals] = useState<readonly PluginConfigEntryRemovalOutput[]>(
    view.removals,
  );
  const [contract, setContract] = useState<DashboardIMSetupContractViewOutput | null>(null);
  const [session, setSession] = useState<DashboardIMSetupSessionStatusViewOutput | null>(null);
  const [sessionProfileName, setSessionProfileName] = useState<string | null>(null);
  const [sessionSubscriptionRevision, setSessionSubscriptionRevision] = useState(0);
  const [qrImage, setQrImage] = useState("");
  const [sessionBusy, setSessionBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [presence, setPresence] = useState<readonly DashboardIMPresenceViewOutput[]>([]);

  useEffect(() => {
    let cancelled = false;
    const read = () => {
      void readImPresenceUiApiV1PluginsImPresenceGet(undefined, routeApi.fetch)
        .then((rows) => {
          if (!cancelled) {
            setPresence(rows);
          }
        })
        .catch(() => {
          if (!cancelled) {
            setPresence([]);
          }
        });
    };
    read();
    const timer = window.setInterval(read, IM_PRESENCE_REFRESH_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [routeApi.fetch]);

  useEffect(() => {
    let cancelled = false;
    setContract(null);
    setError(null);
    void getPluginImContractUiApiV1PluginsNameImContractGet(
      view.name,
      undefined,
      routeApi.fetch,
    ).then((value) => {
      if (!cancelled) {
        setContract(value);
      }
    }).catch((reason: unknown) => {
      if (!cancelled) {
        setError(reason);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [routeApi.fetch, view.name]);

  useEffect(() => {
    let cancelled = false;
    if (session?.qr_content === undefined || session.qr_content === null || session.qr_content === "") {
      setQrImage("");
      return () => {
        cancelled = true;
      };
    }
    void import("qrcode")
      .then((module) => module.toDataURL(session.qr_content ?? "", {
        color: { dark: "#26221d", light: "#ffffff" },
        errorCorrectionLevel: "M",
        margin: 1,
        width: 220,
      }))
      .then((value) => {
        if (!cancelled) {
          setQrImage(value);
        }
      })
      .catch((reason: unknown) => {
        if (!cancelled) {
          setError(reason);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [session?.qr_content]);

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
    setSessionBusy(true);
    setError(null);
    try {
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
    } catch (reason) {
      setError(reason);
    } finally {
      setSessionBusy(false);
    }
  }

  async function refreshSession(): Promise<void> {
    if (session?.session_id === undefined || session.session_id === "") {
      return;
    }
    setSessionBusy(true);
    setError(null);
    try {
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
    } catch (reason) {
      setError(reason);
    } finally {
      setSessionBusy(false);
    }
  }

  function updateProfileField(index: number, key: string, value: string): void {
    setProfiles(profiles.map((profile, profileIndex) =>
      profileIndex === index
        ? { ...profile, fields: { ...profile.fields, [key]: value } }
        : profile,
    ));
  }

  const localValues: JsonObjectOutput = pluginConfigWithField(
    { ...view.local_values },
    IM_PROFILES_FIELD,
    profiles,
  );
  const groups = pluginConfigEntryGroups(
    pluginConfigDraftView(view, localValues, removals),
    view.values.profiles as unknown as readonly Record<string, unknown>[],
    IM_PROFILES_FIELD,
  );

  return (
    <PluginConfigForm
      busy={busy}
      editorKind="im"
      hasFields
      onSubmit={() => onSave({ removals, values: localValues })}
    >
      {contract === null && error === null ? <p className="status-note">{t("plugins.detail.loadingIMContract")}</p> : null}
      <FailureNote failure={error} />
      {profiles.length === 0 && groups.inherited.length === 0 && groups.removed.length === 0 ? (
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
              onChange={(event) => setProfiles(profiles.map((candidate, profileIndex) =>
                profileIndex === index
                  ? { ...candidate, enabled: event.target.checked }
                  : candidate,
              ))}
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
              <Grid as="label" columns="implicit" gap="tight" className="plugin-config-field" key={field.key}>
                <span>{localizedText(field.label)}{field.required ? ` (${t("plugins.detail.requiredField")})` : ""}</span>
                <input
                  className="field"
                  onChange={(event) => updateProfileField(index, field.key, event.target.value)}
                  placeholder={profile.secret_refs?.[field.key] ? t("plugins.detail.storedValuePresent") : ""}
                  required={field.required && profile.secret_refs?.[field.key] === undefined}
                  type={field.secret ? "password" : "text"}
                  value={profile.fields?.[field.key] ?? ""}
                />
                {localizedText(field.helper) === "" ? null : <small>{localizedText(field.helper)}</small>}
                {localizedText(field.validation_hint) === "" ? null : <small>{localizedText(field.validation_hint)}</small>}
              </Grid>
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
      {groups.inherited.map(({ entry, scope, contextOrigin }) => (
        <PluginInheritedConfigEntry
          entry={entry}
          entryKey={String(entry[IM_PROFILE_IDENTITY])}
          fieldName={IM_PROFILES_FIELD}
          key={`inherited-${String(entry[IM_PROFILE_IDENTITY])}`}
          onRemove={(removal) => setRemovals((current) => [...current, removal])}
          scope={scope}
          contextOrigin={contextOrigin}
          summary={(profile) => (
            <Text as="p" role="supporting" className="plugin-capability-note">
              {t("plugins.detail.imInheritedSummary", {
                state: profile.enabled === true
                  ? t("plugins.detail.enabled")
                  : t("plugins.detail.disabled"),
              })}
            </Text>
          )}
        />
      ))}
      {groups.removed.map((entryKey) => (
        <PluginRemovedConfigEntry
          entryKey={entryKey}
          fieldName={IM_PROFILES_FIELD}
          key={`removed-${entryKey}`}
          onRestore={(removal) => setRemovals((current) => current.filter(
            (candidate) => candidate.entry_key !== removal.entry_key
              || candidate.field_name !== removal.field_name,
          ))}
        />
      ))}
    </PluginConfigForm>
  );
}
