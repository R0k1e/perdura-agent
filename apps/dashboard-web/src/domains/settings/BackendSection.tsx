import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { CheckCircle, CopySimple, Plus, Trash } from "@phosphor-icons/react";
import { useState } from "react";
import type { ReactNode } from "react";
import type { UseQueryResult } from "@tanstack/react-query";
import {
  useMutation,
  useQueries,
  useQueryClient,
} from "@tanstack/react-query";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { usePendingPairings } from "@/app/usePendingPairings";
import { IdentityValue, PurposeQrCode } from "@/app/RemoteBackendPrerequisiteGuide";
import { useAppServices } from "@/app/providers";
import { resolveProductUpdateDisplay } from "@/app/productUpdateDisplay";
import { useProductUpdateSummary } from "@/app/useProductUpdateSummary";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { checkHealthUiApiV1HealthCheckPost } from "@/generated/ui/client";
import { t } from "@/infra/i18n/t";
import { ApiError } from "@/infra/platform/apiError";
import { FailureNote } from "@/infra/platform/failurePresentation";
import {
  ReadonlyPanel,
  SettingsRow,
} from "@/primitives/settingsDisplay";
import { HealthItemList } from "@/primitives/HealthItemList";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { Button } from "@/primitives/Button";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { TextField } from "@/primitives/TextField";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import {
  disableBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessDisablePost,
  enableBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessEnablePost,
  loginBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessLoginPost,
  renameBackendDeviceEndpointUiApiV1BackendDevicesDeviceIdRenamePost,
  revokeBackendDeviceEndpointUiApiV1BackendDevicesDeviceIdRevokePost,
  setupBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessSetupPost,
} from "@/generated/ui/client";

import { queryKeys } from "@/infra/query/keys";
import {
  createMutationIntent,
  mutationRequestOptions,
  type MutationIntent,
} from "@/infra/platform/mutationIntent";
import type {
  DashboardRemoteAccessAction,
  DashboardRemoteAccessPhase,
  BackendAccessView,
  BackendSectionView,
  DashboardHealthItemView,
  DashboardHealthReportView,
  HealthStatus,
  RemoteAccessReasonKind,
} from "@/generated/ui/schemas";
import type { ProductUpdateSummary } from "@/generated/ui/schemas";
import { ClientConnectionKind, connectionLabel } from "@/infra/platform/connectionBook";
import { hint, whenTruncated } from "@/primitives/tooltip";

export type BackendSectionQuery = UseQueryResult<BackendSectionView, Error>;

type SettingsGroupIdentity = {
  anchorId: string;
  title: string;
};

type ConnectionStatusDisplay = {
  failingChecks: readonly DashboardHealthItemView[];
  failure: unknown;
  label: string;
  tone: HealthStatus;
};

type GuidedProductUpdatesDisplay = {
  detail: string;
  diagnostic: string | null;
  emphasizeGuide: boolean;
  statusIsFailure: boolean;
};

/**
 * What the access surface says about the host's current phase: one localized
 * sentence, and the external tool's own output when the host captured any.
 */
type AccessStatusDisplay = {
  detail: string | null;
  failure: unknown;
  isFailure: boolean;
  sentence: string;
};

type AccessActionButton = {
  label: string;
  run: () => void;
};

// Every projected action reaches exactly one control. Enable and disable are the
// scope switch's two options, which already read the projection to decide which
// option is selectable, so they carry no label of their own here; the two that
// are not scope choices render as this surface's own button.
const ACCESS_ACTION_BUTTON_LABEL_KEYS = {
  setup: "settings.backendSection.access.actions.setup",
  login: "settings.backendSection.access.actions.login",
  enable: null,
  disable: null,
} as const satisfies Record<DashboardRemoteAccessAction, string | null>;

const REMOTE_ACCESS_REASON_KEYS = {
  "client-not-installed": "settings.backendSection.access.reasons.clientNotInstalled",
  "daemon-not-running": "settings.backendSection.access.reasons.daemonNotRunning",
  "device-not-signed-in":
    "settings.backendSection.access.reasons.deviceNotSignedIn",
  "daemon-ready": "settings.backendSection.access.reasons.daemonReady",
  "funnel-authorization-required":
    "settings.backendSection.access.reasons.funnelAuthorizationRequired",
  "device-authorization-required":
    "settings.backendSection.access.reasons.deviceAuthorizationRequired",
  "login-start-failed": "settings.backendSection.access.reasons.loginStartFailed",
  "login-failed": "settings.backendSection.access.reasons.loginFailed",
  "funnel-port-conflict": "settings.backendSection.access.reasons.funnelPortConflict",
  "funnel-status-unavailable":
    "settings.backendSection.access.reasons.funnelStatusUnavailable",
  "funnel-status-malformed":
    "settings.backendSection.access.reasons.funnelStatusMalformed",
  "funnel-command-failed": "settings.backendSection.access.reasons.funnelCommandFailed",
  "funnel-origin-not-ready":
    "settings.backendSection.access.reasons.funnelOriginNotReady",
  "funnel-origin-timeout": "settings.backendSection.access.reasons.funnelOriginTimeout",
} as const satisfies Record<RemoteAccessReasonKind, string>;

// A phase is a failure when remote access cannot work until the operator
// resolves something on the host. A taken port and a rejected command are both
// that, so both carry failure severity.
const ACCESS_PHASE_IS_FAILURE = {
  unavailable: false,
  "signed-out": false,
  disabled: false,
  "approval-required": false,
  opening: false,
  enabled: false,
  conflict: true,
  failed: true,
} as const satisfies Record<DashboardRemoteAccessPhase, boolean>;

/**
 * The button this surface renders for a projected action, or null when the host
 * projects nothing or projects a scope command, which the scope switch already
 * expresses through the option it makes selectable.
 */
function resolveAccessActionButton(
  action: DashboardRemoteAccessAction | null,
  run: (action: DashboardRemoteAccessAction) => void,
): AccessActionButton | null {
  if (action === null) {
    return null;
  }
  const labelKey = ACCESS_ACTION_BUTTON_LABEL_KEYS[action];
  if (labelKey === null) {
    return null;
  }
  return { label: t(labelKey), run: () => run(action) };
}

/**
 * Turns the host's structured reason into what this surface shows. The kind is
 * an enumerable conclusion and resolves through the catalog, while the detail is
 * an external process's own output and is carried through untranslated, because
 * translating diagnostic evidence destroys it.
 */
function resolveAccessStatusDisplay({
  access,
  queryError,
}: {
  access: BackendAccessView | null;
  queryError: Error | null;
}): AccessStatusDisplay {
  if (access === null) {
    return {
      detail: null,
      failure: queryError,
      isFailure: queryError !== null,
      sentence: t("settings.backendSection.access.statusUnavailable"),
    };
  }
  return {
    detail: access.reason.detail ?? null,
    failure: null,
    isFailure: ACCESS_PHASE_IS_FAILURE[access.phase],
    sentence: t(REMOTE_ACCESS_REASON_KEYS[access.reason.kind]),
  };
}

/**
 * The Connection surface, as rows: where this client reaches the Host, who else
 * may, and the devices that already can. The group title names the surface, so
 * only the sections below it carry a heading of their own.
 */
export function ConnectionsGroup({
  anchorId,
  sectionQuery,
}: SettingsGroupIdentity & { sectionQuery: BackendSectionQuery }) {
  return (
    <Grid as="section" columns="implicit" gap="tight" className="settings-connection-surface" id={anchorId} tabIndex={-1}>
      <ConnectionsBlock />
      <DashboardAccessGroup
        anchorId="settings-connections-dashboard-access"
        sectionQuery={sectionQuery}
        title={t("settings.backendSection.access.groupTitle")}
      />
    </Grid>
  );
}

function resolveGuidedProductUpdatesDisplay(
  summary: ProductUpdateSummary | null,
  versions: ReturnType<typeof resolveProductUpdateDisplay>,
): GuidedProductUpdatesDisplay {
  const tone = versions?.tone ?? "unknown";
  return {
    detail: versions?.statusText ?? t("settings.backendSection.guidedUpdates.unavailableDetail"),
    diagnostic: tone === "unknown" ? summary?.detail ?? null : null,
    emphasizeGuide: tone === "available",
    statusIsFailure: tone === "unknown",
  };
}

const HEALTH_STATUS_LABEL_KEYS = {
  ok: "settings.backendSection.connections.statusHealthy",
  warning: "settings.backendSection.connections.statusDegraded",
  failed: "settings.backendSection.connections.statusFailed",
  unknown: "settings.backendSection.connections.statusUnknown",
} as const satisfies Record<HealthStatus, string>;

/**
 * Grades one connection's reachability. A backend that answered the probe and
 * refused it was reached, so it is graded on what it answered and states that
 * answer in full; only a probe that never got an answer is unreachable.
 */
function resolveConnectionStatusDisplay({
  failure,
  loading,
  report,
}: {
  failure: unknown;
  loading: boolean;
  report: DashboardHealthReportView | undefined;
}): ConnectionStatusDisplay {
  if (loading) {
    return {
      failingChecks: [],
      failure: null,
      label: t("settings.backendSection.connections.statusChecking"),
      tone: "unknown",
    };
  }
  if (failure instanceof ApiError) {
    return {
      failingChecks: [],
      failure,
      label: t("settings.backendSection.connections.statusCheckFailed"),
      tone: "failed",
    };
  }
  if (failure !== null && failure !== undefined) {
    return {
      failingChecks: [],
      failure: null,
      label: t("settings.backendSection.connections.statusUnreachable"),
      tone: "failed",
    };
  }
  if (report === undefined) {
    return {
      failingChecks: [],
      failure: null,
      label: t("settings.backendSection.connections.statusUnknown"),
      tone: "unknown",
    };
  }
  return {
    failingChecks: report.items.filter((item) => item.status !== "ok"),
    failure: null,
    label: t(HEALTH_STATUS_LABEL_KEYS[report.status]),
    tone: report.status,
  };
}

function ConnectionsBlock() {
  const app = useAppServices();
  const { clientFor, runtime } = app;
  const {
    addRemoteConnection,
    connectionBook,
    removeConnection,
    setActiveConnection,
  } = useClientConnectionState();
  const [candidateOrigin, setCandidateOrigin] = useState("");
  const [connectionError, setConnectionError] = useState<unknown>(null);
  const [savingConnection, setSavingConnection] = useState(false);
  const canEditConnections = runtime.mode !== "web-browser";

  const healthResults = useQueries({
    queries: connectionBook.entries.map((entry) => ({
      queryKey: ["connection", "health", entry.id, entry.apiBaseUrl],
      queryFn: () => {
        const api = clientFor(entry.apiBaseUrl);
        return checkHealthUiApiV1HealthCheckPost(
          { profile: "quick" },
          undefined,
          api.fetch,
        );
      },
    })),
  });

  return (
    <Grid columns="single" gap="0" className="settings-connection-rows">
      {connectionBook.entries.length === 0 ? (
        <p className="status-note">{t("settings.backendSection.connections.empty")}</p>
      ) : null}
      {connectionBook.entries.map((entry, index) => {
        const apiOrigin = clientFor(entry.apiBaseUrl).rootUrl();
        const health = healthResults[index];
        const status = resolveConnectionStatusDisplay({
          failure: health?.error,
          loading: health?.isLoading ?? false,
          report: health?.data,
        });
        const isActive = entry.id === connectionBook.activeId;
        const hasDetails = status.failingChecks.length > 0 || status.failure !== null;
        return (
          <Grid align="center" columns="implicit" gap="normal" className={`connection-row${isActive ? " is-active" : ""}`} key={entry.id}>
            <div className="connection-row-label">
              {entry.kind === ClientConnectionKind.Remote ? entry.label : t("settings.backendSection.connections.localAddress")}
            </div>
            <Grid columns="implicit" gap="tight" className="connection-row-identity">
              <strong {...hint(apiOrigin)}>{connectionLabel(apiOrigin)}</strong>
              {isActive && connectionBook.entries.length > 1 ? <span>{t("settings.backendSection.connections.active")}</span> : null}
            </Grid>
            <Row align="center" gap="loose" className="connection-row-controls">
              <Inline as="span" align="center" className={`perdura-text-tertiary perdura-text-tag perdura-text-regular ${`connection-status is-${status.tone}`}`}>{status.label}</Inline>
              {isActive ? null : (
                <Button onClick={() => setActiveConnection(entry.id)}>
                  {t("settings.backendSection.connections.useBackend")}
                </Button>
              )}
              {canEditConnections &&
              entry.kind === ClientConnectionKind.Remote ? (
                <Button
                  aria-label={t("settings.backendSection.connections.removeBackend", {
                    label: entry.label,
                  })}
                  onClick={() => removeConnection(entry.id)}
                  variant="secondary"
                >
                  <Trash size={15} />
                  {t("settings.backendSection.connections.remove")}
                </Button>
              ) : null}
            </Row>
            <FailureNote className="connection-row-failure" failure={status.failure} />
            {hasDetails ? <DisclosurePanel className="connection-row-details" summary={t("settings.backendSection.connections.details")}>
              <code>{apiOrigin}</code>
              <HealthItemList className="connection-row-health" items={status.failingChecks} />
            </DisclosurePanel> : null}
          </Grid>
        );
      })}
      {canEditConnections ? (
        <Grid as="form" columns="implicit" gap="tight"
          className="settings-connection-form"
          onSubmit={(event) => {
            event.preventDefault();
            setConnectionError(null);
            setSavingConnection(true);
            void addRemoteConnection(candidateOrigin)
              .then(() => setCandidateOrigin(""))
              .catch((error: unknown) => {
                setConnectionError(error);
              })
              .finally(() => setSavingConnection(false));
          }}
        >
          <label htmlFor="settings-add-backend">
            {t("settings.backendSection.connections.addBackendLabel")}
          </label>
          <input
            id="settings-add-backend"
            autoComplete="url"
            inputMode="url"
            placeholder={t("app.remoteBackendGuide.urlPlaceholder")}
            value={candidateOrigin}
            onChange={(event) => setCandidateOrigin(event.target.value)}
          />
          <Button
            disabled={savingConnection || candidateOrigin.trim().length === 0}
            type="submit"
            variant="primary"
          >
            <Plus size={15} />
            {savingConnection
              ? t("settings.backendSection.connections.validating")
              : t("settings.backendSection.connections.addBackend")}
          </Button>
          <FailureNote failure={connectionError} />
        </Grid>
      ) : null}
    </Grid>
  );
}

function DashboardAccessGroup({
  anchorId,
  sectionQuery,
  title,
}: SettingsGroupIdentity & { sectionQuery: BackendSectionQuery }) {
  const app = useAppServices();
  const { runtime } = app;
  const { connectionBook } = useClientConnectionState();
  const connectionId = connectionBook.activeId ?? "inactive";
  const hostApi = app.api;
  const queryClient = useQueryClient();
  const [localError, setLocalError] = useState<unknown>(null);
  // Choosing anywhere access before the Host can open it is a choice this surface
  // holds, so the next step shows only once a person asks for it.
  const [choosingRemote, setChoosingRemote] = useState(false);
  const [chosenEarly, setChosenEarly] = useState(false);
  const [rechecking, setRechecking] = useState(false);
  const pairings = usePendingPairings();
  const accessMutation = useMutation({
    mutationFn: async (
      intent: MutationIntent<{ action: DashboardRemoteAccessAction }>,
    ) => {
      const action = intent.action;
      if (action === "setup") {
        return setupBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessSetupPost(
          mutationRequestOptions(intent),
          hostApi.fetch,
        );
      }
      if (action === "login") {
        return loginBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessLoginPost(
          mutationRequestOptions(intent),
          hostApi.fetch,
        );
      }
      if (action === "enable") {
        return enableBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessEnablePost(
          mutationRequestOptions(intent),
          hostApi.fetch,
        );
      }
      return disableBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessDisablePost(
        mutationRequestOptions(intent),
        hostApi.fetch,
      );
    },
    onSuccess: async (accessView) => {
      queryClient.setQueryData<BackendSectionView | undefined>(
        queryKeys.backendSection(connectionId, runtime.mode),
        (current) => (current ? { ...current, access: accessView } : current),
      );
      await queryClient.invalidateQueries({
        queryKey: queryKeys.backendSection(connectionId, runtime.mode),
      });
    },
  });

  async function runAction(action: DashboardRemoteAccessAction) {
    setLocalError(null);
    try {
      await accessMutation.mutateAsync(createMutationIntent({ action }));
    } catch (error) {
      setLocalError(error);
    }
  }

  async function runPairing(
    action: "revoke" | "rename",
    id: string,
    label = "",
  ) {
    setLocalError(null);
    const intent = createMutationIntent({ action, id });
    try {
      const accessView = action === "rename"
        ? await renameBackendDeviceEndpointUiApiV1BackendDevicesDeviceIdRenamePost(id, { label }, mutationRequestOptions(intent), hostApi.fetch)
        : await revokeBackendDeviceEndpointUiApiV1BackendDevicesDeviceIdRevokePost(id, mutationRequestOptions(intent), hostApi.fetch);
      queryClient.setQueryData<BackendSectionView | undefined>(
        queryKeys.backendSection(connectionId, runtime.mode),
        (current) => (current ? { ...current, access: accessView } : current),
      );
      await queryClient.invalidateQueries({
        queryKey: queryKeys.backendSection(connectionId, runtime.mode),
      });
    } catch (error) {
      setLocalError(error);
    }
  }

  const liveAccess = sectionQuery.data?.access ?? null;

  const remoteEnabled = liveAccess?.phase === "enabled";
  const remoteOpening = liveAccess?.phase === "opening";
  const projectedAction = liveAccess?.primary_action ?? null;
  const scopeCommand =
    projectedAction === "enable" || projectedAction === "disable"
      ? projectedAction
      : null;
  // A choice made before the Host could enable access stops reading as selected
  // once it can (or once auto-enable failed), so choosing it again enables it.
  if (
    choosingRemote &&
    chosenEarly &&
    (liveAccess?.phase === "disabled" || liveAccess?.phase === "failed") &&
    scopeCommand === "enable"
  ) {
    setChoosingRemote(false);
    setChosenEarly(false);
  }
  const pairingUrl = liveAccess?.pairing?.dashboard_url ?? null;
  const hostLoginName = liveAccess?.host_login_name ?? null;
  const loginLink = liveAccess?.phase === "approval-required" ? liveAccess.authorization_url : null;
  const status = resolveAccessStatusDisplay({
    access: liveAccess,
    queryError: sectionQuery.error,
  });
  const guideCommand = liveAccess?.guide?.[0] ?? null;
  const showsNextStep = choosingRemote || remoteOpening || status.isFailure || localError !== null;
  // The raw CLI command is a way forward, so it appears only while remote access
  // is not running, and only when the host projects nothing in-app (e.g. tailscale
  // not installed) or as a fallback after a failure (e.g. needs root).
  const setupCommand =
    guideCommand !== null &&
    !remoteEnabled &&
    showsNextStep &&
    (projectedAction === null || status.isFailure || localError !== null)
      ? guideCommand
      : null;
  const loading = sectionQuery.isLoading;
  const busy = accessMutation.isPending;

  return (
    <>
    {liveAccess?.paired_device != null ? (
      <Grid align="center" columns="implicit" gap="normal" className="connection-row">
        <div className="connection-row-label" id={anchorId} tabIndex={-1}>{title}</div>
        <p role="status" className="perdura-text-secondary perdura-text-prose settings-inline-note">{t("settings.backendSection.access.pairedDevice")}</p>
      </Grid>
    ) : <DashboardAccessBlock
      anchorId={anchorId}
      accessMutable={scopeCommand !== null}
      actionButton={showsNextStep ? resolveAccessActionButton(projectedAction, (action) => {
        void runAction(action);
      }) : null}
      actionError={localError}
      busy={busy}
      hostLoginName={hostLoginName}
      loading={loading}
      loginUrl={showsNextStep ? loginLink : null}
      pendingDevices={pairings}
      rechecking={rechecking}
      remoteUrl={remoteEnabled ? liveAccess?.remote_url ?? null : null}
      showsNextStep={showsNextStep}
      onRecheck={() => {
        setRechecking(true);
        void queryClient
          .invalidateQueries({
            queryKey: queryKeys.backendSection(connectionId, runtime.mode),
          })
          .finally(() => setRechecking(false));
      }}
      onSelectLocal={() => {
        setChoosingRemote(false);
        setChosenEarly(false);
        setLocalError(null);
        void runAction("disable");
      }}
      onSelectRemote={() => {
        setChoosingRemote(true);
        setChosenEarly(scopeCommand !== "enable");
        if (scopeCommand === "enable") void runAction("enable");
      }}
      qrUrl={pairingUrl}
      showRecheck={!remoteEnabled}
      accessEnabled={remoteEnabled}
      remoteChosen={remoteEnabled || remoteOpening || choosingRemote}
      setupCommand={setupCommand}
      status={status}
      title={title}
    />}
    <Grid as="section" columns="single" gap="tight" className="settings-connection-section">
      <h2 id="settings-connections-authorized-devices" tabIndex={-1}>{t("settings.backendSection.access.devicesTitle")}</h2>
      <AuthorizedDevices
        access={liveAccess}
        error={sectionQuery.error}
        loading={sectionQuery.isLoading}
        onRename={(deviceId, label) => { void runPairing("rename", deviceId, label); }}
        onRevoke={(deviceId) => { void runPairing("revoke", deviceId); }}
      />
    </Grid>
    </>
  );
}

function DashboardAccessBlock({
  anchorId,
  accessEnabled,
  accessMutable,
  actionButton,
  actionError,
  busy,
  hostLoginName,
  loading,
  loginUrl,
  onRecheck,
  onSelectLocal,
  onSelectRemote,
  pendingDevices,
  qrUrl,
  rechecking,
  remoteChosen,
  remoteUrl,
  setupCommand,
  showRecheck,
  showsNextStep,
  status,
  title,
}: {
  anchorId: string;
  accessEnabled: boolean;
  accessMutable: boolean;
  actionButton: AccessActionButton | null;
  actionError: unknown;
  busy: boolean;
  hostLoginName: string | null;
  loading: boolean;
  loginUrl?: string | null;
  onRecheck: () => void;
  onSelectLocal: () => void;
  onSelectRemote: () => void;
  pendingDevices: ReturnType<typeof usePendingPairings>;
  qrUrl: string | null;
  rechecking: boolean;
  remoteChosen: boolean;
  remoteUrl: string | null;
  setupCommand: string | null;
  showRecheck: boolean;
  showsNextStep: boolean;
  status: AccessStatusDisplay;
  title: string;
}) {
  return (
    <>
      <Grid align="center" columns="implicit" gap="normal" className="connection-row">
        <div className="connection-row-label" id={anchorId} tabIndex={-1}>{title}</div>
        <Grid columns="implicit" gap="tight" className="connection-row-identity">
          {loading ? <LoadingIndicator label={t("settings.backendSection.access.loadingLabel")} size="sm" /> : null}
        </Grid>
        <Grid columns="implicit" gap="normal" aria-label={t("settings.backendSection.access.scopeAriaLabel")} className="settings-scope-switch" role="group">
          <Button
            aria-pressed={!remoteChosen}
            className={`settings-scope-option${!remoteChosen ? " is-active" : ""}`}
            disabled={accessEnabled && !accessMutable}
            onClick={() => { if (remoteChosen) onSelectLocal(); }}
            {...hint(t("settings.backendSection.access.localOnlyDetail"))}
            variant="row"
          >
            {t("settings.backendSection.access.localOnlyTitle")}
          </Button>
          <Button
            aria-pressed={remoteChosen}
            className={`settings-scope-option${remoteChosen ? " is-active" : ""}`}
            disabled={busy}
            onClick={() => {
              if (!remoteChosen || (status.isFailure && accessMutable && !accessEnabled)) {
                onSelectRemote();
              }
            }}
            {...hint(t("settings.backendSection.access.remoteDetail"))}
            variant="row"
          >
            {t("settings.backendSection.access.remoteTitle")}
          </Button>
        </Grid>
      </Grid>
      {showsNextStep ? (
        <Grid align="center" columns="implicit" gap="normal" className="connection-row connection-row--next-step">
          <div className="connection-row-label" />
          <Grid columns="implicit" gap="tight" className="connection-next-step">
            {status.failure !== null ? (
              <FailureNote context={status.sentence} failure={status.failure} />
            ) : status.isFailure ? (
              <FailureNote failure={status.sentence} />
            ) : (
              <Text as="p" role="prose" tone="secondary" className="settings-inline-note">{status.sentence}</Text>
            )}
            {setupCommand !== null ? <Text as="p" role="prose" tone="secondary" className="settings-inline-note">{t("settings.backendSection.access.runCommand")} <code className="settings-setup-command">{setupCommand}</code></Text> : null}
            {loginUrl ? <a className="settings-setup-link" href={loginUrl} rel="noopener noreferrer" target="_blank">{loginUrl}</a> : null}
            {status.detail !== null ? <ReadonlyPanel label={t("settings.backendSection.access.hostOutputLabel")} value={status.detail} /> : null}
            <FailureNote failure={actionError} />
          </Grid>
          <Row align="center" gap="loose" className="connection-row-controls">
            {showRecheck ? (
              <Button className="settings-access-action" disabled={busy || loading || rechecking} onClick={onRecheck} variant="secondary">
                {rechecking ? t("settings.backendSection.access.checking") : t("settings.backendSection.access.recheck")}
              </Button>
            ) : null}
            {actionButton !== null ? (
              <Button className="settings-access-action" disabled={busy || loading} onClick={actionButton.run} variant="primary">
                <CheckCircle size={16} />
                {busy ? t("settings.backendSection.access.working") : actionButton.label}
              </Button>
            ) : null}
          </Row>
        </Grid>
      ) : null}
      {hostLoginName !== null && remoteChosen ? (
        <Grid align="center" columns="implicit" gap="normal" className="connection-row">
          <div className="connection-row-label">{t("settings.backendSection.access.signedInAsLabel")}</div>
          <Grid columns="implicit" gap="tight" className="connection-row-identity"><IdentityValue>{hostLoginName}</IdentityValue></Grid>
        </Grid>
      ) : null}
      {remoteUrl === null ? null : <PublicUrlRow url={remoteUrl} />}
      {accessEnabled ? <RemoteConnectionGuide dashboardUrl={qrUrl} /> : null}
      <PendingDevices pairings={pendingDevices} />
    </>
  );
}

function PublicUrlRow({ url }: { url: string }) {
  const { copied, copy } = useCopyToClipboard();
  return <Grid align="center" columns="implicit" gap="normal" className="connection-row">
    <div className="connection-row-label">{t("settings.backendSection.access.publicUrl")}</div>
    <Grid columns="implicit" gap="tight" className="connection-row-identity"><strong {...whenTruncated()}>{url}</strong></Grid>
    <Row align="center" gap="loose" className="connection-row-controls">
      <Button onClick={() => copy(url)} variant="secondary"><CopySimple aria-hidden="true" size={15} />{t(copied ? "settings.backendSection.access.copied" : "settings.backendSection.access.copy")}</Button>
    </Row>
  </Grid>;
}

// The QR carries no code to read: after scanning, the phone shows one and this
// computer's Allow prompt shows the same, so a person compares them there.
function RemoteConnectionGuide({ dashboardUrl }: { dashboardUrl: string | null }) {
  return (
    <Grid as="section" columns="single" gap="tight" className="settings-connection-section">
      <h2>{t("settings.backendSection.access.connectAnotherDevice")}</h2>
      <Grid columns="implicit" gap="normal" className="settings-remote-guide">
        {dashboardUrl !== null ? <PurposeQrCode label={t("settings.backendSection.access.openDashboardQr")} url={dashboardUrl} /> : null}
        <Grid columns="single" gap="tight" className="settings-remote-guide-copy">
          <strong>{t("settings.backendSection.access.scanThenAllow")}</strong>
          <small>{t("settings.backendSection.access.qrLifetime")}</small>
        </Grid>
      </Grid>
    </Grid>
  );
}

/** Requests waiting for this computer, each with what a person checks before allowing it. */
function PendingDevices({ pairings }: { pairings: ReturnType<typeof usePendingPairings> }) {
  if (pairings.pending.length === 0) return null;
  return <Grid as="section" columns="single" gap="tight" className="settings-connection-section">
    <h2>{t("settings.backendSection.access.pendingHeading")}</h2>
    {pairings.pending.map((device) => <Grid align="center" columns="implicit" gap="normal" className="connection-row" data-pairing-id={device.pairing_id} key={device.pairing_id}>
      <div className="connection-row-label">{device.label}</div>
      <Grid columns="implicit" gap="tight" className="connection-row-identity">
        <span>{t("settings.backendSection.access.pendingSource", { address: device.source_address })} · {t("settings.backendSection.access.pairingCodeLabel", { code: device.display_code })}</span>
        <span className="pairing-device-detail">{device.user_agent}</span>
      </Grid>
      <Row align="center" gap="loose" className="connection-row-controls">
        <Button disabled={pairings.deciding} onClick={() => pairings.decide(device.pairing_id, false)} variant="secondary">{t("settings.backendSection.access.denyDevice")}</Button>
        <Button disabled={pairings.deciding} onClick={() => pairings.decide(device.pairing_id, true)} variant="primary">{t("settings.backendSection.access.allowDevice")}</Button>
      </Row>
    </Grid>)}
    <FailureNote failure={pairings.failure} />
  </Grid>;
}

function AuthorizedDevices({ access, error, loading, onRename, onRevoke }: {
  access: BackendAccessView | null;
  error: Error | null;
  loading: boolean;
  onRename: (deviceId: string, label: string) => void;
  onRevoke: (deviceId: string) => void;
}) {
  if (access === null) {
    return loading
      ? <LoadingIndicator label={t("settings.backendSection.access.devicesLoading")} />
      : <FailureNote failure={error ?? t("settings.backendSection.access.devicesUnavailable")} />;
  }
  const devices = access.devices ?? [];
  return <Grid columns="single" gap="0" className="settings-connection-rows">
    {error !== null ? <FailureNote failure={error} /> : null}
    {devices.length === 0
      ? <Grid align="center" columns="implicit" gap="normal" className="connection-row"><p className="status-note">{t("settings.backendSection.access.noDevices")}</p></Grid>
      : devices.map((device) => <Grid align="center" columns="implicit" gap="normal" className="connection-row" key={device.device_id} data-device-id={device.device_id}>
        <div className="connection-row-label">{device.label}</div>
        <Grid columns="implicit" gap="tight" className="connection-row-identity">
          {device.device_id === access.paired_device?.device_id ? <span>{t("settings.backendSection.access.currentDevice")}</span> : null}
          <span>{t("settings.backendSection.access.pairedAt")} <time dateTime={device.created_at}>{new Date(device.created_at).toLocaleString()}</time></span>
          <span>{t("settings.backendSection.access.lastSeen")} <time dateTime={device.last_seen_at}>{new Date(device.last_seen_at).toLocaleString()}</time></span>
        </Grid>
        {access.can_manage_devices === true ? <Row align="center" gap="loose" className="connection-row-controls">
          <DeviceRename device={device} onRename={onRename} />
          <Button onClick={() => onRevoke(device.device_id)} variant="secondary">{t("settings.backendSection.access.revokeDevice")}</Button>
        </Row> : null}
      </Grid>)}
  </Grid>;
}

function DeviceRename({ device, onRename }: {
  device: NonNullable<BackendAccessView["devices"]>[number];
  onRename: (deviceId: string, label: string) => void;
}) {
  const [editing, setEditing] = useState(false);
  const [label, setLabel] = useState(device.label);
  const save = () => {
    if (!label.trim()) return;
    onRename(device.device_id, label.trim());
    setEditing(false);
  };
  return <>
    <Button variant="secondary" onClick={() => { setLabel(device.label); setEditing(true); }}>{t("settings.backendSection.access.renameDevice")}</Button>
    <AppDialog open={editing} title={t("settings.backendSection.access.deviceName")} heightTier="form" onClose={() => setEditing(false)} actions={<>
      <Button onClick={() => setEditing(false)}>{t("settings.backendSection.access.cancelRename")}</Button>
      <Button variant="primary" disabled={!label.trim()} onClick={save}>{t("settings.backendSection.access.saveName")}</Button>
    </>}>
      <TextField ariaLabel={t("settings.backendSection.access.deviceName")} value={label} maxLength={120} onChange={setLabel} onSubmit={save} />
    </AppDialog>
  </>;
}

/** One row: the installed version, what is known about the latest, and the actions. */
function UpdateRow({
  actions,
  anchorId,
  checking,
  failure,
  onRecheck,
  statusDetail,
  statusDiagnostic,
  statusIsFailure,
  versions,
}: {
  actions: ReactNode;
  anchorId: string;
  checking: boolean;
  failure: unknown;
  onRecheck: () => void;
  statusDetail: string;
  statusDiagnostic: string | null;
  statusIsFailure: boolean;
  versions: ReturnType<typeof resolveProductUpdateDisplay>;
}) {
  const hasFailure = failure !== null && failure !== undefined;
  return (
    <SettingsRow anchorId={anchorId} className="setting-row setting-row--flat" label={t("settings.backendSection.updates.versionLabel")}>
      <Row align="center" gap="normal" className="settings-update-summary">
        <Cluster gap="tight" className="settings-update-line">
          {versions !== null ? <strong>{versions.currentVersion}</strong> : null}
          {checking ? (
            <LoadingIndicator label={t("settings.backendSection.updates.loadingLabel")} size="sm" />
          ) : statusIsFailure && !hasFailure ? (
            <FailureNote failure={statusDetail} />
          ) : !hasFailure ? (
            <span>{statusDetail}</span>
          ) : null}
          {versions?.showBackendVersion ? <Text as="small" role="prose" tone="secondary" className="settings-inline-note">{t("settings.backendSection.updates.backendVersion", { version: versions.backendVersionLabel })}</Text> : null}
        </Cluster>
        <Row align="center" gap="normal" className="settings-actions">
          <Button disabled={checking} onClick={onRecheck} variant="secondary">
            {checking ? t("settings.backendSection.updates.checking") : t("settings.backendSection.updates.recheck")}
          </Button>
          {actions}
        </Row>
      </Row>
      {!checking && !hasFailure && statusDiagnostic !== null ? <DisclosurePanel className="failure-note__details" summary={t("app.productUpdate.diagnosticDetails")}><code className="failure-note__origin-text">{statusDiagnostic}</code></DisclosurePanel> : null}
      {hasFailure ? <FailureNote failure={failure} /> : null}
    </SettingsRow>
  );
}

export function ProductUpdatesGroup({
  anchorId,
}: SettingsGroupIdentity) {
  const shell = useWorkspaceShellStore();
  const summaryQuery = useProductUpdateSummary();
  const [rechecking, setRechecking] = useState(false);
  const versions = resolveProductUpdateDisplay(summaryQuery.data);
  const display = resolveGuidedProductUpdatesDisplay(summaryQuery.data ?? null, versions);
  return (
    <UpdateRow
      actions={
        <Button
          onClick={() => shell.setUpdateDialogOpen(true)}
          variant={display.emphasizeGuide ? "primary" : "secondary"}
        >
          {t("settings.backendSection.guidedUpdates.openGuide")}
        </Button>
      }
      anchorId={anchorId}
      checking={Boolean(summaryQuery.isLoading) || rechecking}
      failure={summaryQuery.error}
      onRecheck={() => {
        setRechecking(true);
        void Promise.resolve(summaryQuery.refetch()).finally(() =>
          setRechecking(false),
        );
      }}
      statusDetail={display.detail}
      statusDiagnostic={display.diagnostic}
      statusIsFailure={display.statusIsFailure}
      versions={versions}
    />
  );
}
