import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { CheckCircle, CopySimple, Plus, Trash } from "@phosphor-icons/react";
import { useEffect, useState, type ReactNode } from "react";
import type { UseQueryResult } from "@tanstack/react-query";
import {
  useQueries,
  useQueryClient,
} from "@tanstack/react-query";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { usePendingPairings } from "@/app/usePendingPairings";
import { IdentityValue, PurposeQrCode } from "@/app/RemoteBackendPrerequisiteGuide";
import { useAppServices } from "@/app/providers";
import { RemoteOriginField, useRemoteConnectionForm } from "@/app/RemoteConnectionForm";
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
import { useAction } from "@/primitives/useAction";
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
import { ClientConnectionKind, connectionLabel } from "@/infra/platform/connectionBook";
import { hint, whenTruncated } from "@/primitives/tooltip";

export type BackendSectionQuery = UseQueryResult<BackendSectionView, Error>;

type ConnectionStatusDisplay = {
  failingChecks: readonly DashboardHealthItemView[];
  failure: unknown;
  label: string;
  tone: HealthStatus;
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
  "funnel-closing-unconfirmed": "settings.backendSection.access.reasons.funnelClosingUnconfirmed",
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
}: { anchorId: string; sectionQuery: BackendSectionQuery }) {
  return (
    <Grid as="section" columns="implicit" gap="tight" className="settings-connection-surface" id={anchorId} tabIndex={-1}>
      <ConnectionsBlock />
      <DashboardAccessGroup sectionQuery={sectionQuery} />
    </Grid>
  );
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
  const stated = (label: string, tone: HealthStatus, shown: unknown = null): ConnectionStatusDisplay => ({ failingChecks: [], failure: shown, label, tone });
  if (loading) return stated(t("settings.backendSection.connections.statusChecking"), "unknown");
  if (failure instanceof ApiError) return stated(t("settings.backendSection.connections.statusCheckFailed"), "failed", failure);
  if (failure !== null && failure !== undefined) return stated(t("settings.backendSection.connections.statusUnreachable"), "failed");
  if (report === undefined) return stated(t("settings.backendSection.connections.statusUnknown"), "unknown");
  return { ...stated(t(HEALTH_STATUS_LABEL_KEYS[report.status]), report.status), failingChecks: report.items.filter((item) => item.status !== "ok") };
}

/** One row of the surface: what it is about, what is so, and what a person can do. */
function ConnectionRow({ children, className, controls, identity, label, labelId, ...data }: {
  children?: ReactNode;
  className?: string;
  controls?: ReactNode;
  identity?: ReactNode;
  label?: ReactNode;
  labelId?: string;
  "data-device-id"?: string;
  "data-pairing-id"?: string;
}) {
  return (
    <Grid align="center" columns="implicit" gap="normal" className={className === undefined ? "connection-row" : `connection-row ${className}`} {...data}>
      <div className="connection-row-label" id={labelId} tabIndex={labelId === undefined ? undefined : -1}>{label}</div>
      {identity === undefined ? null : <Grid columns="implicit" gap="tight" className="connection-row-identity">{identity}</Grid>}
      {controls === undefined ? null : <Row align="center" gap="loose" className="connection-row-controls">{controls}</Row>}
      {children}
    </Grid>
  );
}

function ConnectionsBlock() {
  const app = useAppServices();
  const { clientFor, runtime } = app;
  const { connectionBook, removeConnection, setActiveConnection } = useClientConnectionState();
  const form = useRemoteConnectionForm();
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
          <ConnectionRow
            className={isActive ? "is-active" : undefined}
            controls={<>
              <Inline as="span" align="center" className={`perdura-text-tertiary perdura-text-tag perdura-text-regular connection-status is-${status.tone}`}>{status.label}</Inline>
              {isActive ? null : <Button onClick={() => setActiveConnection(entry.id)}>{t("settings.backendSection.connections.useBackend")}</Button>}
              {canEditConnections && entry.kind === ClientConnectionKind.Remote ? (
                <Button aria-label={t("settings.backendSection.connections.removeBackend", { label: entry.label })} onClick={() => removeConnection(entry.id)} variant="secondary">
                  <Trash size={15} />
                  {t("settings.backendSection.connections.remove")}
                </Button>
              ) : null}
            </>}
            identity={<>
              <strong {...hint(apiOrigin)}>{connectionLabel(apiOrigin)}</strong>
              {isActive && connectionBook.entries.length > 1 ? <span>{t("settings.backendSection.connections.active")}</span> : null}
            </>}
            key={entry.id}
            label={entry.kind === ClientConnectionKind.Remote ? entry.label : t("settings.backendSection.connections.localAddress")}
          >
            <FailureNote className="connection-row-failure" failure={status.failure} />
            {hasDetails ? <DisclosurePanel className="connection-row-details" summary={t("settings.backendSection.connections.details")}>
              <code>{apiOrigin}</code>
              <HealthItemList className="connection-row-health" items={status.failingChecks} />
            </DisclosurePanel> : null}
          </ConnectionRow>
        );
      })}
      {canEditConnections ? (
        <Grid as="form" columns="implicit" gap="tight" className="settings-connection-form" onSubmit={form.submit}>
          <RemoteOriginField form={form} id="settings-add-backend" label={t("settings.backendSection.connections.addBackendLabel")} />
          <Button disabled={form.blocked} type="submit" variant="primary">
            <Plus size={15} />
            {form.connecting
              ? t("settings.backendSection.connections.validating")
              : t("settings.backendSection.connections.addBackend")}
          </Button>
          <FailureNote failure={form.failure} />
        </Grid>
      ) : null}
    </Grid>
  );
}

function DashboardAccessGroup({ sectionQuery }: { sectionQuery: BackendSectionQuery }) {
  const { api, runtime } = useAppServices();
  const { connectionBook } = useClientConnectionState();
  const sectionKey = queryKeys.backendSection(connectionBook.activeId ?? "inactive", runtime.mode);
  const queryClient = useQueryClient();
  const { busy, failure: localError, run, setFailure: setLocalError } = useAction();
  // Choosing anywhere access before the Host can open it is a choice this surface
  // holds, so the next step shows only once a person asks for it.
  const [choice, setChoice] = useState<"prerequisite" | "enable" | null>(null);
  const [rechecking, setRechecking] = useState(false);
  const pairings = usePendingPairings();

  /** Shows the access a change answered with, then reads the section again. */
  async function settle(change: Promise<BackendAccessView>) {
    const access = await change;
    queryClient.setQueryData<BackendSectionView | undefined>(sectionKey, (current) => (current ? { ...current, access } : current));
    await queryClient.invalidateQueries({ queryKey: sectionKey });
  }

  function changeDevice(change: Promise<BackendAccessView>) {
    setLocalError(null);
    void settle(change).catch(setLocalError);
  }

  async function runAction(action: DashboardRemoteAccessAction) {
    const send = {
      setup: setupBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessSetupPost,
      login: loginBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessLoginPost,
      enable: enableBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessEnablePost,
      disable: disableBackendRemoteAccessEndpointUiApiV1BackendRemoteAccessDisablePost,
    }[action];
    await run(() => settle(send(mutationRequestOptions(createMutationIntent({ action })), api.fetch)));
  }

  const liveAccess = sectionQuery.data?.access ?? null;

  const remoteEnabled = liveAccess?.phase === "enabled";
  const remoteOpening = liveAccess?.phase === "opening";
  const projectedAction = liveAccess?.primary_action ?? null;
  const maybePublic = liveAccess !== null && liveAccess.mapping !== "closed" && !remoteEnabled && !remoteOpening;
  const unknown = liveAccess === null || maybePublic;
  const canRetry = projectedAction === "enable" || liveAccess?.reason.kind === "funnel-closing-unconfirmed";
  const canClose = projectedAction === "disable" || (maybePublic && canRetry);
  const loginLink = liveAccess?.phase === "approval-required" ? liveAccess.authorization_url : null;
  const status = resolveAccessStatusDisplay({
    access: liveAccess,
    queryError: sectionQuery.error,
  });
  const choosingPrerequisite = choice === "prerequisite" && !canRetry && !status.isFailure;
  const choosingRemote = choosingPrerequisite || (choice === "enable" && !remoteEnabled);
  const remoteChosen = !unknown && (remoteEnabled || remoteOpening || choosingPrerequisite);
  const localChosen = !unknown && !remoteChosen;
  const { refetch } = sectionQuery;
  useEffect(() => {
    if (remoteOpening || busy || liveAccess?.paired_device != null) return;
    const timer = window.setInterval(() => {
      void refetch({ cancelRefetch: false });
    }, 5000);
    return () => window.clearInterval(timer);
  }, [busy, liveAccess?.paired_device, refetch, remoteOpening]);
  const guideCommand = liveAccess?.guide?.[0] ?? null;
  const showsNextStep = maybePublic || choosingRemote || remoteOpening
    || (choice !== null && liveAccess?.phase === "approval-required") || status.isFailure || localError !== null;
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
  // A projected scope command is expressed by the option it makes selectable.
  const actionLabelKey = projectedAction === null ? null : ACCESS_ACTION_BUTTON_LABEL_KEYS[projectedAction];
  const heading = { label: t("settings.backendSection.access.groupTitle"), labelId: "settings-connections-dashboard-access" };

  return (
    <>
    {liveAccess?.paired_device != null ? (
      <ConnectionRow {...heading}>
        <p role="status" className="perdura-text-secondary perdura-text-prose settings-inline-note">{t("settings.backendSection.access.pairedDevice")}</p>
      </ConnectionRow>
    ) : <>
      <ConnectionRow {...heading} identity={loading ? <LoadingIndicator label={t("settings.backendSection.access.loadingLabel")} size="sm" /> : null}>
        <Grid columns="implicit" gap="normal" aria-label={t("settings.backendSection.access.scopeAriaLabel")} className="settings-scope-switch" role="group">
          <Button
            aria-pressed={localChosen}
            className={`settings-scope-option${localChosen ? " is-active" : ""}`}
            disabled={busy || loading || (liveAccess !== null && (remoteEnabled || unknown) && !canClose)}
            onClick={() => {
              if (localChosen) return;
              setChoice(null);
              setLocalError(null);
              const waitingForLogin = liveAccess?.phase === "approval-required" && projectedAction === null;
              if (canClose || liveAccess === null || waitingForLogin) void runAction("disable");
            }}
            {...hint(t("settings.backendSection.access.localOnlyDetail"))}
            variant="row"
          >
            {t("settings.backendSection.access.localOnlyTitle")}
          </Button>
          <Button
            aria-pressed={remoteChosen}
            className={`settings-scope-option${remoteChosen ? " is-active" : ""}`}
            // The first answer says what choosing it does; a choice before it would be dropped.
            disabled={busy || loading || (unknown && !canRetry)}
            onClick={() => {
              if (!remoteChosen) {
                setChoice(canRetry ? "enable" : "prerequisite");
                if (canRetry) void runAction("enable");
                else if (status.isFailure && projectedAction === "login") void runAction("login");
              }
            }}
            {...hint(t("settings.backendSection.access.remoteDetail"))}
            variant="row"
          >
            {t("settings.backendSection.access.remoteTitle")}
          </Button>
        </Grid>
      </ConnectionRow>
      {showsNextStep ? (
        <ConnectionRow className="connection-row--next-step">
          <Grid columns="implicit" gap="tight" className="connection-next-step">
            {status.failure !== null ? (
              <FailureNote context={status.sentence} failure={status.failure} />
            ) : status.isFailure ? (
              <FailureNote failure={status.sentence} />
            ) : (
              <Text as="p" role="prose" tone="secondary" className="settings-inline-note">{status.sentence}</Text>
            )}
            {maybePublic ? <FailureNote failure={t(canClose ? "settings.backendSection.access.maybePublic" : "settings.backendSection.access.publicUnconfirmed")} /> : null}
            {setupCommand !== null ? <Text as="p" role="prose" tone="secondary" className="settings-inline-note">{t("settings.backendSection.access.runCommand")} <code className="settings-setup-command">{setupCommand}</code></Text> : null}
            {loginLink ? <a className="settings-setup-link" href={loginLink} rel="noopener noreferrer" target="_blank">{loginLink}</a> : null}
            {status.detail !== null ? <ReadonlyPanel label={t("settings.backendSection.access.hostOutputLabel")} value={status.detail} /> : null}
            <FailureNote failure={localError} />
          </Grid>
          <Row align="center" gap="loose" className="connection-row-controls">
            {!remoteEnabled ? (
              <Button
                className="settings-access-action"
                disabled={busy || loading || rechecking}
                onClick={() => {
                  setRechecking(true);
                  void queryClient.invalidateQueries({ queryKey: sectionKey }).finally(() => setRechecking(false));
                }}
                variant="secondary"
              >
                {rechecking ? t("settings.backendSection.access.checking") : t("settings.backendSection.access.recheck")}
              </Button>
            ) : null}
            {projectedAction !== null && actionLabelKey !== null ? (
              <Button className="settings-access-action" disabled={busy || loading} onClick={() => { void runAction(projectedAction); }} variant="primary">
                <CheckCircle size={16} />
                {busy ? t("settings.backendSection.access.working") : t(actionLabelKey)}
              </Button>
            ) : null}
          </Row>
        </ConnectionRow>
      ) : null}
      {liveAccess?.host_login_name != null && (remoteChosen || (choosingRemote && !unknown)) ? (
        <ConnectionRow identity={<IdentityValue>{liveAccess.host_login_name}</IdentityValue>} label={t("settings.backendSection.access.signedInAsLabel")} />
      ) : null}
      {remoteEnabled && liveAccess.remote_url != null ? <PublicUrlRow url={liveAccess.remote_url} /> : null}
      {remoteEnabled ? <RemoteConnectionGuide dashboardUrl={liveAccess.pairing?.dashboard_url ?? null} /> : null}
      <PendingDevices pairings={pairings} />
    </>}
    <Grid as="section" columns="single" gap="tight" className="settings-connection-section">
      <h2 id="settings-connections-authorized-devices" tabIndex={-1}>{t("settings.backendSection.access.devicesTitle")}</h2>
      <AuthorizedDevices
        access={liveAccess}
        error={sectionQuery.error}
        loading={sectionQuery.isLoading}
        onRename={(id, label) => { changeDevice(renameBackendDeviceEndpointUiApiV1BackendDevicesDeviceIdRenamePost(id, { label }, mutationRequestOptions(createMutationIntent({ action: "rename", id })), api.fetch)); }}
        onRevoke={(id) => { changeDevice(revokeBackendDeviceEndpointUiApiV1BackendDevicesDeviceIdRevokePost(id, mutationRequestOptions(createMutationIntent({ action: "revoke", id })), api.fetch)); }}
      />
    </Grid>
    </>
  );
}

function PublicUrlRow({ url }: { url: string }) {
  const { copied, copy } = useCopyToClipboard();
  return <ConnectionRow
    controls={<Button onClick={() => copy(url)} variant="secondary"><CopySimple aria-hidden="true" size={15} />{t(copied ? "settings.backendSection.access.copied" : "settings.backendSection.access.copy")}</Button>}
    identity={<strong {...whenTruncated()}>{url}</strong>}
    label={t("settings.backendSection.access.publicUrl")}
  />;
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
    {pairings.pending.map((device) => <ConnectionRow
      controls={<>
        <Button disabled={pairings.deciding} onClick={() => pairings.decide(device.pairing_id, false)} variant="secondary">{t("settings.backendSection.access.denyDevice")}</Button>
        <Button disabled={pairings.deciding} onClick={() => pairings.decide(device.pairing_id, true)} variant="primary">{t("settings.backendSection.access.allowDevice")}</Button>
      </>}
      data-pairing-id={device.pairing_id}
      identity={<>
        <span>{t("settings.backendSection.access.pendingSource", { address: device.source_address })} · {t("settings.backendSection.access.pairingCodeLabel", { code: device.display_code })}</span>
        <span className="pairing-device-detail">{device.user_agent}</span>
      </>}
      key={device.pairing_id}
      label={device.label}
    />)}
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
      : devices.map((device) => <ConnectionRow
        controls={access.can_manage_devices === true ? <>
          <DeviceRename device={device} onRename={onRename} />
          <Button onClick={() => onRevoke(device.device_id)} variant="secondary">{t("settings.backendSection.access.revokeDevice")}</Button>
        </> : undefined}
        data-device-id={device.device_id}
        identity={<>
          {device.device_id === access.paired_device?.device_id ? <span>{t("settings.backendSection.access.currentDevice")}</span> : null}
          <span>{t("settings.backendSection.access.pairedAt")} <time dateTime={device.created_at}>{new Date(device.created_at).toLocaleString()}</time></span>
          <span>{t("settings.backendSection.access.lastSeen")} <time dateTime={device.last_seen_at}>{new Date(device.last_seen_at).toLocaleString()}</time></span>
        </>}
        key={device.device_id}
        label={device.label}
      />)}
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
export function ProductUpdatesGroup({ anchorId }: { anchorId: string }) {
  const shell = useWorkspaceShellStore();
  const { data, error, isLoading, refetch } = useProductUpdateSummary();
  const [rechecking, setRechecking] = useState(false);
  const checking = Boolean(isLoading) || rechecking;
  const versions = resolveProductUpdateDisplay(data);
  const tone = versions?.tone ?? "unknown";
  const detail = versions?.statusText ?? t("settings.backendSection.guidedUpdates.unavailableDetail");
  const diagnostic = tone === "unknown" ? data?.detail ?? null : null;
  return (
    <SettingsRow anchorId={anchorId} className="setting-row setting-row--flat" label={t("settings.backendSection.updates.versionLabel")}>
      <Row align="center" gap="normal" className="settings-update-summary">
        <Cluster gap="tight" className="settings-update-line">
          {versions !== null ? <strong>{versions.currentVersion}</strong> : null}
          {checking ? (
            <LoadingIndicator label={t("settings.backendSection.updates.loadingLabel")} size="sm" />
          ) : error !== null ? null : tone === "unknown" ? <FailureNote failure={detail} /> : <span>{detail}</span>}
          {versions?.showBackendVersion ? <Text as="small" role="prose" tone="secondary" className="settings-inline-note">{t("settings.backendSection.updates.backendVersion", { version: versions.backendVersionLabel })}</Text> : null}
        </Cluster>
        <Row align="center" gap="normal" className="settings-actions">
          <Button
            disabled={checking}
            onClick={() => {
              setRechecking(true);
              void Promise.resolve(refetch()).finally(() => setRechecking(false));
            }}
            variant="secondary"
          >
            {checking ? t("settings.backendSection.updates.checking") : t("settings.backendSection.updates.recheck")}
          </Button>
          <Button onClick={() => shell.setUpdateDialogOpen(true)} variant={tone === "available" ? "primary" : "secondary"}>
            {t("settings.backendSection.guidedUpdates.openGuide")}
          </Button>
        </Row>
      </Row>
      {!checking && error === null && diagnostic !== null ? <DisclosurePanel className="failure-note__details" summary={t("app.productUpdate.diagnosticDetails")}><code className="failure-note__origin-text">{diagnostic}</code></DisclosurePanel> : null}
      <FailureNote failure={error} />
    </SettingsRow>
  );
}
