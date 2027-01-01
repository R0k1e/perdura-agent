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
import type {
  DashboardContextDirectoryItemViewOutput,
  UsageViewOutput,
} from "@/generated/ui/schemas";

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

// Unknown renders unknown: an observation with no recorded measurement has
// none, and no zero is invented for it.
export const UNKNOWN_VALUE = "—";

export function fmtDurationMs(value: number | null | undefined): string {
  if (value === null || value === undefined) {
    return UNKNOWN_VALUE;
  }
  if (value >= 1000) {
    return t("observability.runtime.duration.seconds", { value: fmtNum(value / 1000) });
  }
  return t("observability.runtime.duration.milliseconds", { value: fmtNum(value) });
}

export function fmtTokenOrUnknown(value: number | null | undefined): string {
  if (value === null || value === undefined) {
    return UNKNOWN_VALUE;
  }
  return fmtTokens(value);
}

export function costLabel(basis: string, cost: number): string {
  if (basis === "none") {
    return t("observability.usage.costUnknown");
  }
  return `$${cost.toFixed(cost < 1 ? 4 : 2)}`;
}

export type SpendView = Pick<
  UsageViewOutput["summary"],
  "cost_basis" | "total_cost" | "includes_subscription" | "measured_cost" | "unmeasured_call_count"
>;

// One call without reported usage leaves the full cost unknown. The measured
// calls still have theirs, so it is shown with the number it leaves out.
export function shownCost(spend: SpendView): {
  cost: string;
  subscription: string | undefined;
  excluded: string | undefined;
} {
  const measured = spend.measured_cost;
  if (spend.cost_basis !== "none" || measured?.total_cost == null) {
    return {
      cost: costLabel(spend.cost_basis, spend.total_cost ?? 0),
      subscription: spend.includes_subscription ? t("personal.receipt.total.subscription") : undefined,
      excluded: undefined,
    };
  }
  return {
    cost: costLabel(measured.cost_basis ?? "none", measured.total_cost),
    subscription: measured.includes_subscription ? t("personal.receipt.total.subscription") : undefined,
    excluded: t("observability.usage.costWithoutUnmeasured", { count: spend.unmeasured_call_count ?? 0 }),
  };
}

export function fmtClock(value: number | null | undefined): string {
  return formatClockInstant(value, { withSeconds: true, unrecorded: UNKNOWN_VALUE });
}

export function fmtIsoClock(value: string | null | undefined): string {
  if (value === null || value === undefined) {
    return UNKNOWN_VALUE;
  }
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) {
    return UNKNOWN_VALUE;
  }
  return fmtClock(epochSecondsFromMillis(parsed));
}
