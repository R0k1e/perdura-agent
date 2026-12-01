import { Cluster, Grid, Inline } from "@/primitives/StyleUtilities";
import { useApiReconnecting } from "@/app/useApiReconnecting";
import { useAppServices } from "@/app/providers";
import { useConnectionProjectionStatus } from "@/app/NativeProjectionReconciler";
import { useEffect, useId, useRef, useState, useSyncExternalStore } from "react";
import { GearSix } from "@phosphor-icons/react";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { t } from "@/infra/i18n/t";
import { ClientConnectionKind } from "@/infra/platform/connectionBook";
import { useBackendSectionQuery } from "@/infra/query/backendSectionQuery";
import { Button } from "@/primitives/Button";
import { CapacityMeter, CapacityMeterTone } from "@/primitives/CapacityMeter";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";
import { StatusDot } from "@/primitives/StatusDot";
import { resolveInstanceStatusDisplay } from "./instanceStatusDisplay";
import { getInstanceStatusAlertThreshold, subscribeInstanceStatusAlertThreshold } from "./instanceStatusThreshold";
import { accountUsageWindowViews } from "@/infra/platform/accountUsagePresentation";
import { SandboxNotice } from "./SandboxNotice";
import { useLiveStreamState } from "./LiveConnectionNotice";

export function PersonalSpaceCard() {
  const { activeConnection } = useClientConnectionState();
  const { api } = useAppServices();
  const retryingRead = useApiReconnecting(api);
  const streamConnected = useConnectionProjectionStatus(activeConnection?.id ?? "inactive");
  const live = useLiveStreamState(api);
  const stopped = live.phase === "stopped";
  const reconnecting = !stopped && (retryingRead || !streamConnected);
  const sectionQuery = useBackendSectionQuery();
  const { openCenter } = useWorkspaceNavigation();
  const quotaAnchorRef = useRef<HTMLButtonElement>(null);
  const detailsRef = useRef<HTMLDivElement>(null);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [openScope, setOpenScope] = useState<string | null>(null);
  const detailsId = useId();
  const alertThresholdPercent = useSyncExternalStore(subscribeInstanceStatusAlertThreshold, getInstanceStatusAlertThreshold, getInstanceStatusAlertThreshold);
  const usage = sectionQuery.data?.account_usage;
  const scope = JSON.stringify([activeConnection?.id, usage?.model_name, usage?.provider, usage?.access_mode]);
  const cancelClose = () => {
    if (closeTimer.current !== null) clearTimeout(closeTimer.current);
    closeTimer.current = null;
  };
  useEffect(() => {
    setOpenScope(null);
    return () => { if (closeTimer.current !== null) clearTimeout(closeTimer.current); };
  }, [scope]);
  if (activeConnection === null) return null;
  const windows = usage ? accountUsageWindowViews(usage, alertThresholdPercent) : [];
  // A rate-limited or unavailable read keeps the last good windows, which stay readable.
  const lastGoodShown = usage?.error_code != null && windows.length > 0;
  const primary = !sectionQuery.isPending && usage?.supported && usage.access_ready && (!usage.error || lastGoodShown) ? windows[0] : undefined;
  const remainingPercent = primary?.remainingPercent ?? null;
  const display = resolveInstanceStatusDisplay({
    connectionName: activeConnection.kind === ClientConnectionKind.Local ? t("shell.sidebarNav.localConnection") : activeConnection.label,
    connected: !sectionQuery.isError,
  });
  const statusLabel = stopped ? t("shell.liveConnection.stoppedShort") : reconnecting ? t("app.apiCredential.reconnecting") : sectionQuery.isPending ? t("shell.sidebarNav.connectionUnknown") : display.connectionLabel;
  const quotaStatus = sectionQuery.isPending ? t("shell.sidebarNav.limitsLoading")
    : usage?.error && !lastGoodShown ? t(usage.access_ready ? "shell.sidebarNav.limitsUnavailable" : "shell.sidebarNav.limitsNeedSetup")
    : usage && !usage.supported ? t("shell.sidebarNav.limitsUnsupported")
    : usage && !usage.access_ready ? t("shell.sidebarNav.limitsNeedSetup")
    : !usage || windows.length === 0 ? t("shell.sidebarNav.limitsUnavailable")
    : sectionQuery.isError ? t("shell.sidebarNav.limitsRefreshFailed") : null;
  const open = openScope === scope;
  const openDetails = () => { cancelClose(); setOpenScope(scope); };
  const closeDetails = () => { cancelClose(); setOpenScope(null); };
  const leaveDetails = () => {
    if (document.activeElement === quotaAnchorRef.current) return;
    cancelClose();
    closeTimer.current = setTimeout(() => {
      setOpenScope(current => current === scope ? null : current);
      closeTimer.current = null;
    }, 180);
  };
  return <Grid columns="implicit" className="personal-space" role="region" aria-label={t("shell.sidebarNav.personalSpace")}>
    <SandboxNotice sandbox={sectionQuery.data?.diagnostics.sandbox} />
    <Button ref={quotaAnchorRef} className="personal-space-settings" variant="row" aria-label={t("shell.sidebarNav.connectionSettings", { connection: display.connectionName, status: statusLabel })} aria-expanded={open} aria-controls={open ? detailsId : undefined} aria-describedby={open ? detailsId : undefined}
      onPointerEnter={event => { if (event.pointerType !== "touch") openDetails(); }} onPointerLeave={leaveDetails} onFocus={openDetails}
      onKeyDown={event => { if (event.key === "Escape" && open) { event.preventDefault(); event.stopPropagation(); closeDetails(); } }}
      onBlur={event => { if (!(event.relatedTarget instanceof Node && detailsRef.current?.contains(event.relatedTarget))) closeDetails(); }}
      onClick={() => { closeDetails(); openCenter("settings"); }}>
      <Cluster as="span" wrap="nowrap" gap="normal" className="personal-space-heading">
        <span className="personal-space-connection">{display.connectionName}</span>
        <Inline as="span" align="center" className="personal-space-status" role="status" aria-label={statusLabel}><StatusDot tone={stopped ? "danger" : reconnecting || sectionQuery.isPending ? "neutral" : sectionQuery.isError ? "danger" : "active"} /><span className="sr-only">{statusLabel}</span></Inline>
        {remainingPercent === null ? null : <span className="personal-space-percent">{remainingPercent}%</span>}
        <GearSix aria-hidden="true" size={16} />
      </Cluster>
      <span className="personal-space-quota">
        <span className="sr-only">{t("shell.sidebarNav.limitsLabel")}</span>
        <span role={remainingPercent === null ? "img" : "meter"} aria-label={primary ? t("shell.sidebarNav.limitsMeter", { window: primary.label }) : quotaStatus ?? t("shell.sidebarNav.limitsUnavailable")} aria-valuemin={remainingPercent === null ? undefined : 0} aria-valuemax={remainingPercent === null ? undefined : 100} aria-valuenow={remainingPercent ?? undefined}>
          <CapacityMeter fraction={remainingPercent === null ? null : remainingPercent / 100} tone={remainingPercent === null ? CapacityMeterTone.Neutral : primary?.tone ?? CapacityMeterTone.Neutral} />
        </span>
      </span>
    </Button>
    <AnchoredPopover open={open} anchorRef={quotaAnchorRef} onDismiss={closeDetails} placement="top-start" className="personal-space-quota-details" role="tooltip" id={detailsId} onPointerEnter={cancelClose} onPointerLeave={leaveDetails}>
      <Grid columns="implicit" gap="normal" ref={detailsRef} className="personal-space-quota-copy">
        {quotaStatus ? <p role="status">{quotaStatus}</p> : null}
        {windows.map((window, index) => <Grid columns="implicit" gap="tight" className="personal-space-quota-window" key={`${window.label}:${index}`}>
          <div><span>{window.label}</span><strong>{window.remainingPercent === null ? t("settings.modelsSection.accountUsage.unavailable") : t("shell.sidebarNav.limitsRemaining", { percent: window.remainingPercent })}</strong></div>
          {window.resetDetail ? <p>{window.resetDetail}</p> : null}
        </Grid>)}
      </Grid>
    </AnchoredPopover>
  </Grid>;
}
