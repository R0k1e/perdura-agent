import { Grid, Row } from "@/primitives/StyleUtilities";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { useAppServices } from "@/app/providers";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { checkHealthUiApiV1HealthCheckPost, latestHealthUiApiV1HealthGet } from "@/generated/ui/client";
import type { DashboardHealthReportViewOutput } from "@/generated/ui/schemas";
import { scopedSettingsDocumentQueryOptions } from "@/infra/query/scopedSettingsDocumentQuery";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { getLocale } from "@/infra/i18n/locale";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { Button } from "@/primitives/Button";
import { HelpMark } from "@/primitives/HelpMark";
import { SettingsGroup } from "@/primitives/settingsDisplay";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { hint } from "@/primitives/tooltip";

export function ExecutionEnvironment({ readOnly }: { readOnly?: boolean } = {}) {
  const { activeConnection } = useClientConnectionState();
  const connectionId = activeConnection?.id ?? "unavailable";
  return <ConnectionExecutionEnvironment key={connectionId} connectionId={connectionId} readOnly={readOnly} />;
}

/** A stored report this old is checked again on the next visit. */
const STORED_REPORT_MAX_AGE_SECONDS = 24 * 60 * 60;

/**
 * Whether the stored report answers what this page shows: it holds the runtime
 * checks and was measured within a day. Anything else is checked once on entry.
 */
export function storedRuntimeReportIsCurrent(report: DashboardHealthReportViewOutput, nowSeconds: number): boolean {
  const measuredAt = report.measured_at ?? null;
  return measuredAt !== null
    && nowSeconds - measuredAt < STORED_REPORT_MAX_AGE_SECONDS
    && report.items.some((item) => item.id === "runtime.core");
}

function ConnectionExecutionEnvironment({ connectionId, readOnly }: { connectionId: string; readOnly: boolean | undefined }) {
  const { api } = useAppServices();
  const settings = useQuery({ ...scopedSettingsDocumentQueryOptions(api, connectionId, { scope: "instance" }), enabled: readOnly === undefined });
  const canRecheck = readOnly === undefined ? settings.data?.read_only === false : !readOnly;
  // Visiting reads the stored report; it checks only when that report cannot
  // answer, and the recheck button always checks.
  const recheckRequested = useRef(false);
  const health = useQuery({
    queryKey: queryKeys.runtimeCapabilities(connectionId),
    queryFn: async ({ signal }) => {
      const recheck = recheckRequested.current;
      recheckRequested.current = false;
      if (canRecheck && recheck) return checkHealthUiApiV1HealthCheckPost({ profile: "runtime" }, { signal }, api.fetch);
      const stored = await latestHealthUiApiV1HealthGet({ signal }, api.fetch);
      return canRecheck && !storedRuntimeReportIsCurrent(stored, Date.now() / 1000)
        ? checkHealthUiApiV1HealthCheckPost({ profile: "runtime" }, { signal }, api.fetch)
        : stored;
    },
    enabled: readOnly !== undefined || settings.isSuccess,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    retry: false,
  });
  return <ExecutionEnvironmentView report={health.data} pending={health.isFetching}
    error={health.error ?? settings.error} canRecheck={canRecheck} onRecheck={() => {
      if (!canRecheck) return;
      recheckRequested.current = true;
      void health.refetch();
    }} />;
}

export function ExecutionEnvironmentView({ report, pending, error, canRecheck, onRecheck }: {
  report: DashboardHealthReportViewOutput | undefined;
  pending: boolean;
  error: unknown;
  canRecheck: boolean;
  onRecheck: () => void;
}) {
  const features = [
    { id: "runtime.core", label: t("setup.executionEnvironment.core"), help: t("setup.executionEnvironment.coreHelp"), unavailable: t("setup.executionEnvironment.coreUnavailable") },
    { id: "runtime.playwright", label: t("setup.executionEnvironment.browser"), help: t("setup.executionEnvironment.browserHelp"), unavailable: t("setup.executionEnvironment.browserUnavailable") },
    { id: "runtime.sandbox", label: t("setup.executionEnvironment.sandbox"), help: t("setup.executionEnvironment.sandboxHelp"), unavailable: t("setup.executionEnvironment.sandboxUnavailable") },
  ];
  return <SettingsGroup title={t("setup.executionEnvironment.title")} action={
    <Button data-action="recheck-environment" disabled={pending || !canRecheck} onClick={onRecheck} variant="secondary">
      {t(pending ? "setup.executionEnvironment.checking" : "setup.executionEnvironment.recheck")}
    </Button>
  }>
    {report?.measured_at != null ? <p className="status-note environment-measured">{t("setup.executionEnvironment.measured", { time: new Date(report.measured_at * 1000).toLocaleString(getLocale()) })}</p> : null}
    {error ? <DisclosurePanel summary={<span className="status-error">{t("setup.executionEnvironment.recheckFailed")}</span>}><FailureNote failure={error} /></DisclosurePanel> : null}
    {!canRecheck ? <p className="status-note">{t("setup.executionEnvironment.readOnly")}</p> : null}
    <ul className="environment-status-list">{features.map((feature) => {
      const item = report?.items.find((candidate) => candidate.id === feature.id);
      const ready = item?.status === "ok" && item.code !== "optional-unavailable";
      const tone = item === undefined ? "off" : ready ? "ok" : "warning";
      const status = <span className="badge environment-status" data-tone={tone} role="status" {...hint(ready ? undefined : feature.unavailable)}>{t(item ? ready ? "setup.executionEnvironment.ready" : "setup.executionEnvironment.unavailable" : pending ? "setup.executionEnvironment.checking" : "setup.executionEnvironment.unchecked")}</span>;
      const identity = <><span className="environment-status-name"><strong>{feature.label}</strong><HelpMark text={feature.help} /></span>{status}</>;
      return <li key={feature.id} data-capability={feature.id}>
        {item ? <DisclosurePanel summaryClassName="environment-status-row" summary={identity}>
          <Grid columns="single" gap="normal" className="environment-diagnostics"><p>{item.message}</p>{item.code ? <code>{item.code}</code> : null}
          {!ready && item.guide ? <PreparationCommand command={item.guide} requiresSudo={item.requires_sudo} /> : null}</Grid>
        </DisclosurePanel> : <Row align="center" gap="normal" className="environment-status-row">{identity}</Row>}
      </li>;
    })}
    </ul>
  </SettingsGroup>;
}

function PreparationCommand({ command, requiresSudo = false }: { command: string; requiresSudo?: boolean }) {
  const clipboard = useCopyToClipboard();
  return <div className="environment-preparation-command">
    <div><code>{command}</code><small className="status-note">{t(requiresSudo ? "setup.executionEnvironment.administrator" : "setup.executionEnvironment.terminal")}</small></div>
    <Button variant="secondary" onClick={() => clipboard.copy(command)}>
      {t(clipboard.copied ? "setup.executionEnvironment.copied" : "setup.executionEnvironment.copy")}
    </Button>
  </div>;
}
