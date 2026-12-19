import { Cluster, Text } from "@/primitives/StyleUtilities";
import { Button } from "@/primitives/Button";
import { ApiError } from "@/infra/platform/apiError";
import { Warning } from "@phosphor-icons/react";
import type { UseQueryResult } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { t } from "@/infra/i18n/t";
import { getLocale } from "@/infra/i18n/locale";
import { shortId } from "@/infra/shortId";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { epochSecondsFromMillis, formatClockInstant } from "@/primitives/timeFormat";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";

// Small presentational primitives shared across the observability panel
// modules, plus the numeric formatters they render through. Single authority
// for these — do not re-derive a parallel "Metric" in a panel. Byte counts are
// not domain-specific and are formatted by `@/primitives/byteSize`.

export function Panel({
  title,
  icon,
  note,
  children,
}: {
  title: string;
  icon: ReactNode;
  note?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="observability-panel-surface">
      <Cluster gap="normal" className="panel-title">
        {icon}
        <h2>{title}</h2>
        {note ? <Text role="supporting" className="panel-title-note">{note}</Text> : null}
      </Cluster>
      {children}
    </section>
  );
}

export function Metric({
  label,
  value,
  detail,
  sampledAt,
  secondLine,
}: {
  label: string;
  value: string;
  detail?: string;
  sampledAt?: string;
  secondLine?: string;
}) {
  return (
    <div className={`metric ${value.length > 11 ? "is-long" : ""}`}>
      <span>{label}</span>
      <strong>{value}{secondLine === undefined ? null : <><br />{secondLine}</>}</strong>
      {detail ? <small>{detail}</small> : null}
      {sampledAt === undefined ? null : (
        <small className="metric-sample">
          {t("observability.runtime.sampledAt", { time: sampledAt })}
        </small>
      )}
    </div>
  );
}

export function ErrorPanel({ failure }: { failure: unknown }) {
  return (
    <div className="error-state">
      <Warning size={20} />
      <strong>{t("observability.primitives.errorHeading")}</strong>
      {failure instanceof ApiError ? <FailureNote failure={failure} /> : <p>{t("observability.primitives.connectionError")}</p>}
    </div>
  );
}

// A panel that states its own failure instead of taking the page down with it:
// a diagnostics surface is worth reading precisely when one read is failing.
export function PanelBody<T>({
  query,
  children,
}: {
  query: UseQueryResult<T>;
  children: (data: T) => ReactNode;
}) {
  if (query.status === "pending") {
    return (
      <LoadingIndicator layout="block" label={t("observability.systemView.loadingLabel")} />
    );
  }
  if (query.status === "error") {
    return <><ErrorPanel failure={query.error} /><Button onClick={() => { void query.refetch(); }}>{t("observability.verdict.refresh")}</Button></>;
  }
  return <>{children(query.data)}</>;
}

export function displayContext(context: DashboardContextDirectoryItemViewOutput): string {
  return context.title || context.instructions || shortId(context.context_id);
}

export function fmtNum(value: number | null | undefined): string {
  return new Intl.NumberFormat(getLocale(), { maximumFractionDigits: 1 }).format(value ?? 0);
}

export function fmtTokens(value: number | null | undefined): string {
  const safeValue = value ?? 0;
  if (Math.abs(safeValue) >= 1_000_000) return `${(safeValue / 1_000_000).toFixed(1)}M`;
  if (Math.abs(safeValue) >= 1_000) return `${(safeValue / 1_000).toFixed(1)}K`;
  return fmtNum(safeValue);
}

export function fmtPercent(value: number | null | undefined): string {
  return `${((value ?? 0) * 100).toFixed(1)}%`;
}

// Unknown renders unknown: an observation with no recorded clock has none, and
// no substitute is invented for it. Single authority for every clock this
// surface renders.
const NO_CLOCK = "—";

export function fmtClock(value: number | null | undefined): string {
  return formatClockInstant(value, { withSeconds: true, unrecorded: NO_CLOCK });
}

export function fmtIsoClock(value: string | null | undefined): string {
  if (value === null || value === undefined) {
    return NO_CLOCK;
  }
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) {
    return NO_CLOCK;
  }
  return fmtClock(epochSecondsFromMillis(parsed));
}
