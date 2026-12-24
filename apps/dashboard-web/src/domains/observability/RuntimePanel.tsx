import { Grid, Text } from "@/primitives/StyleUtilities";
import { Database, Pulse } from "@phosphor-icons/react";
import type { UseQueryResult } from "@tanstack/react-query";
import type { DashboardHealthReportViewOutput } from "@/generated/ui/schemas";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { formatSpan } from "@/primitives/span";
import { formatByteSize } from "@/primitives/byteSize";
import { HealthItemList } from "@/primitives/HealthItemList";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import {
  ErrorPanel,
  Metric,
  Panel,
  PanelBody,
  fmtIsoClock,
  fmtNum,
} from "./SystemViewPrimitives";
import { formatDuration } from "./TracesPanel";
import type {
  RuntimeStatsViewOutput,
  StoreBytesViewOutput,
} from "@/generated/ui/schemas";

// One i18n key per FileEnforcementStrength value (perdura.abi.execution.process_boundary),
// so the Dashboard reads the same distinction the backend resolved
// rather than collapsing it back into a generic "degraded" string. The value
// names strength only, never a mechanism -- the mechanism behind a degraded
// reading surfaces in `degradation_detail` below instead.
const FILE_ENFORCEMENT_KEY = {
  strict: "observability.runtime.fileEnforcementStrict",
  degraded_python_only: "observability.runtime.fileEnforcementDegradedPythonOnly",
  unconfined: "observability.runtime.fileEnforcementUnconfined",
} as const satisfies Record<RuntimeStatsViewOutput["process_boundary"]["file_enforcement"], string>;

function isolationReading(
  boundary: RuntimeStatsViewOutput["process_boundary"],
): string {
  if (boundary.isolation_released) return t("observability.runtime.fullAccess");
  if (boundary.kind === "managed_process") return t("observability.runtime.noSystemSandbox");
  return t(`observability.runtime.boundaryKind.${boundary.kind}`);
}

// The Instance cache areas the runtime creates (`instance_cache.area(...)`
// callers). The report names each by its directory, so an area this build
// does not know keeps its directory name, which is an identifier.
const CACHE_AREA_KEY: Readonly<Record<string, TranslationKey>> = {
  "context-runtime": "observability.runtime.cacheArea.contextRuntime",
  discarded: "observability.runtime.cacheArea.discarded",
  "external-catalog": "observability.runtime.cacheArea.externalCatalog",
  "plugin-declarations": "observability.runtime.cacheArea.pluginDeclarations",
  "plugin-packages": "observability.runtime.cacheArea.pluginPackages",
  "process-scratch": "observability.runtime.cacheArea.processScratch",
};

function cacheAreaName(root: string): string {
  const key = CACHE_AREA_KEY[root];
  return key === undefined ? root : t(key);
}

const STARTUP_PHASE_KEY = {
  config_load: "observability.runtime.phaseConfigLoad",
  plugin_declaration: "observability.runtime.phasePluginDeclaration",
  browser_probe: "observability.runtime.phaseBrowserProbe",
  process_boundary: "observability.runtime.phaseProcessBoundary",
  store_open: "observability.runtime.phaseStoreOpen",
  store_recover: "observability.runtime.phaseStoreRecover",
  provider_init: "observability.runtime.phaseProviderInit",
  http_ready: "observability.runtime.phaseHttpReady",
} as const satisfies Record<RuntimeStatsViewOutput["startup"]["phases"][number]["name"], string>;

/**
 * The stored health report and the sampled process gauges, together, because
 * they answer one question: what state is this runtime in. Neither carries a
 * change event, so each states the instant it was measured instead of implying
 * it is current — opening a diagnostics page must not itself run the checks it
 * reports on.
 */
export function RuntimePanel({
  healthQuery,
  statsQuery,
}: {
  healthQuery: UseQueryResult<DashboardHealthReportViewOutput>;
  statsQuery: UseQueryResult<RuntimeStatsViewOutput>;
}) {
  return (
    <Panel
      icon={<Pulse size={16} />}
      note={t("observability.runtime.storedReportNote")}
      title={t("observability.runtime.title")}
    >
      <PanelBody query={statsQuery}>
        {(stats) => <RuntimeGauges healthQuery={healthQuery} stats={stats} />}
      </PanelBody>
      <Grid columns="single" gap="tight" className="observability-subpanel">
        {healthQuery.status === "error" ? (
          <ErrorPanel failure={healthQuery.error} />
        ) : healthQuery.data === undefined ? null : healthQuery.data.items.length ===
          0 ? (
          <SurfaceEmptyState
            body={t("observability.runtime.checksEmptyDetail")}
            icon={<Database aria-hidden="true" size={20} />}
            title={t("observability.runtime.checksEmptyTitle")}
          />
        ) : (
          <HealthItemList items={healthQuery.data.items} />
        )}
      </Grid>
    </Panel>
  );
}

function RuntimeGauges({
  healthQuery,
  stats,
}: {
  healthQuery: UseQueryResult<DashboardHealthReportViewOutput>;
  stats: RuntimeStatsViewOutput;
}) {
  const sampledAt = fmtIsoClock(stats.timestamp);
  const degradationCode = stats.process_boundary.degradation_code ?? null;
  return (
    <>
      <Grid columns="implicit" gap="0" className="metric-grid">
        <Metric
          label={t("observability.runtime.healthLabel")}
          value={healthQuery.data === undefined ? t("observability.runtime.healthUnread") : t(`primitives.healthStatus.${healthQuery.data.status}`)}
          detail={
            healthQuery.data === undefined
              ? undefined
              : t(`observability.runtime.healthProfile.${healthQuery.data.profile}`)
          }
          sampledAt={sampledAt}
        />
        <Metric
          label={t("observability.runtime.isolationLabel")}
          value={isolationReading(stats.process_boundary)}
          detail={
            degradationCode === null
              ? t("observability.runtime.isolationIntact", {
                  guarantees: fmtNum(stats.process_boundary.guarantees.length),
                })
              : degradationCode === "unsandboxed" || degradationCode === "dangerous_skip"
                ? t("observability.runtime.fullAccess")
                : t("observability.runtime.isolationDegraded", { code: degradationCode })
          }
        />
        <Metric
          label={t("observability.runtime.contextsLabel")}
          value={fmtNum(stats.contexts.total)}
          detail={t("observability.runtime.contextsDetail", {
            open: fmtNum(stats.contexts.open),
            closed: fmtNum(stats.contexts.closed),
          })}
        />
        <Metric
          label={t("observability.runtime.inferencesLabel")}
          value={fmtNum(stats.inferences.total)}
          detail={t("observability.runtime.inferencesDetail", {
            running: fmtNum(stats.inferences.running),
            suspended: fmtNum(stats.inferences.suspended),
          })}
        />
        <Metric
          label={t("observability.runtime.codeRunsLabel")}
          value={fmtNum(stats.code_runs.total)}
          detail={t("observability.runtime.codeRunsDetail", {
            running: fmtNum(stats.code_runs.running),
            today: fmtNum(stats.code_runs.settled_today),
          })}
        />
        <Metric
          label={t("observability.runtime.memoryLabel")}
          value={formatByteSize(stats.process.rss_bytes)}
          detail={t("observability.runtime.memoryDetail", {
            agents: formatByteSize(stats.process.agents_rss_bytes),
            total: formatByteSize(stats.process.system_total_bytes),
          })}
          sampledAt={sampledAt}
        />
        <Metric
          label={t("observability.runtime.uptimeLabel")}
          value={formatSpan(stats.uptime_seconds)}
          detail={t("observability.runtime.uptimeDetail", {
            pid: String(stats.process.pid),
          })}
        />
        <Metric
          label={t("observability.runtime.startupLabel")}
          value={formatDuration(stats.startup.duration_ns)}
          detail={t("observability.runtime.startupDetail", {
            phases: fmtNum(stats.startup.phases.length),
          })}
        />
      </Grid>
      {stats.startup.phases.length > 0 ? (
        <Grid columns="implicit" gap="0" className="metric-grid">
          {stats.startup.phases.map((phase) => (
            <Metric
              key={phase.name}
              label={t(STARTUP_PHASE_KEY[phase.name])}
              value={formatDuration(phase.duration_ns)}
            />
          ))}
        </Grid>
      ) : null}
      <Grid columns="implicit" gap="0" className="metric-grid observability-storage-grid">
        <StoreBytesMetric
          detail={t("observability.runtime.stateDetail")}
          figure={stats.storage.state_bytes}
          label={t("observability.runtime.stateLabel")}
        />
        {stats.storage.cache_roots.map((row) => (
          <StoreBytesMetric
            detail={t("observability.runtime.cacheRootDetail")}
            figure={row.usage}
            key={row.root}
            label={t("observability.runtime.cacheRootLabel", { root: cacheAreaName(row.root) })}
          />
        ))}
        <StoreBytesMetric
          detail={t("observability.runtime.sharedEnvironmentsDetail")}
          figure={stats.storage.shared_task_environment_bytes}
          label={t("observability.runtime.sharedEnvironmentsLabel")}
        />
      </Grid>
      <Text as="p" role="supporting" className="observability-note">
        {t("observability.runtime.fileEnforcementLabel")}:{" "}
        {t(FILE_ENFORCEMENT_KEY[stats.process_boundary.file_enforcement])}
      </Text>
      {stats.process_boundary.degradation_detail ? (
        <Text as="p" role="supporting" className="observability-note">{stats.process_boundary.degradation_detail}</Text>
      ) : null}
    </>
  );
}

/**
 * One measured store figure. A failed measurement says so and carries its
 * reason; it is never drawn as zero.
 */
export function StoreBytesMetric({
  detail,
  figure,
  label,
}: {
  detail: string;
  figure: StoreBytesViewOutput;
  label: string;
}) {
  const measured = figure.bytes ?? null;
  return (
    <Metric
      detail={measured === null ? (figure.unavailable_reason ?? undefined) : detail}
      label={label}
      value={
        measured === null
          ? t("observability.runtime.storageUnavailable")
          : formatByteSize(measured)
      }
    />
  );
}
