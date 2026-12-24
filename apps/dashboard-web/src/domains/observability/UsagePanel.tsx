import { Fragment } from "react";
import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { ChartLine, Coins, Database, Gauge, Warning } from "@phosphor-icons/react";
import { ListDisclosure } from "@/primitives/ListDisclosure";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { providerDisplayName } from "@/domains/modelRegistry/subscriptionImport";
import { t } from "@/infra/i18n/t";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { epochSecondsFromMillis, formatClockInstant } from "@/primitives/timeFormat";
import {
  Metric,
  PanelBody,
  fmtNum,
  fmtPercent,
  fmtTokens,
} from "./SystemViewPrimitives";
import { useUsageQuery } from "./observabilityQueries";
import type {
  FailedModelCallsViewOutput,
  UsageHistoryBucketViewOutput,
  UsageViewOutput,
} from "@/generated/ui/schemas";

const HISTORY_BUCKETS_SHOWN = 12;
const MODEL_ROWS_SHOWN = 6;

function costLabel(basis: string, cost: number): string {
  if (basis === "none") {
    return t("observability.usage.costUnknown");
  }
  return `$${cost.toFixed(cost < 1 ? 4 : 2)}`;
}

type Spend = Pick<UsageViewOutput["summary"], "cost_basis" | "total_cost" | "includes_subscription" | "measured_cost" | "unmeasured_call_count">;

// One call without reported usage leaves the full cost unknown. The measured
// calls still have theirs, so it is shown with the number it leaves out.
function shownCost(spend: Spend): { cost: string; subscription: string | undefined; excluded: string | undefined } {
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

function shortBucket(value: string): string {
  const time = Date.parse(value);
  if (!Number.isFinite(time)) {
    return value;
  }
  return formatClockInstant(epochSecondsFromMillis(time));
}

// Token volume over time as proportional bars. The scale is the busiest bucket
// in the window, so an idle instance does not render a misleading full bar.
function TokenHistory({
  buckets,
}: {
  buckets: readonly UsageHistoryBucketViewOutput[];
}) {
  const shown = buckets.slice(-HISTORY_BUCKETS_SHOWN);
  const peak = Math.max(
    1,
    ...shown.map((bucket) => bucket.input_tokens + bucket.output_tokens),
  );
  return (
    <Grid as="ol" columns="single" gap="tight" className="usage-history">
      {shown.map((bucket) => {
        const total = bucket.input_tokens + bucket.output_tokens;
        const cachedShare = bucket.input_tokens
          ? bucket.cached_input_tokens / bucket.input_tokens
          : 0;
        return (
          <Grid as="li" columns="implicit" gap="tight" className="usage-history-row" key={bucket.bucket_start}>
            <Text role="metadata">{shortBucket(bucket.bucket_start)}</Text>
            <span className="usage-history-track">
              <span
                className="usage-history-bar"
                style={{ inlineSize: `${(total / peak) * 100}%` }}
              >
                <span
                  className="usage-history-cached"
                  style={{ inlineSize: `${cachedShare * 100}%` }}
                />
              </span>
            </span>
            <code>{fmtTokens(total)}</code>
          </Grid>
        );
      })}
    </Grid>
  );
}

function ModelUsageRows({ rows }: { rows: UsageViewOutput["by_model"] }) {
  return <Grid columns="single" gap="normal">
    {rows.map((row) => ({ row, spent: shownCost(row) })).map(({ row, spent }) => (
      <Row align="center" gap="normal" className="quiet-row" key={`${row.provider}:${row.model_name}`}>
        <span>
          {t("observability.usage.byModelRowLabel", {
            provider: row.provider ? providerDisplayName(row.provider) : t("observability.usage.unknownModel"),
            model: row.model_name || t("observability.usage.unknownModel"),
          })}
          {spent.excluded === undefined ? null : <><br /><Text as="small" role="metadata">{spent.excluded}</Text></>}
        </span>
        <code>
          {t("observability.usage.byModelRowValue", {
            tokens: fmtTokens(row.total_input_tokens),
            cost: spent.cost,
          })}
          {spent.subscription === undefined ? null : <><br />{spent.subscription}</>}
        </code>
      </Row>
    ))}
  </Grid>;
}

// The calls that gave their request no answer. The totals above include them,
// so this says which part of the spending bought nothing.
function FailedCalls({ failed }: { failed: FailedModelCallsViewOutput }) {
  return (
    <Grid as="section" columns="single" gap="tight" className="observability-subpanel" aria-label={t("observability.usage.failedTitle")}>
      <Cluster gap="normal" className="panel-title">
        <Warning size={16} />
        <h3>{t("observability.usage.failedTitle")}</h3>
        <Text as="small" role="metadata" className="observability-usage-window">
          {t("observability.usage.failedIncluded")}
        </Text>
      </Cluster>
      <Row align="center" gap="normal" className="quiet-row">
        <span>{t("observability.usage.failedCalls")}</span>
        <code>{fmtNum(failed.call_count)}</code>
      </Row>
      {failed.call_count > failed.unmeasured_call_count ? (
        <Row align="center" gap="normal" className="quiet-row">
          <span>{t("observability.usage.failedSpendLabel")}</span>
          <code>
            {t("observability.usage.failedSpend", {
              input: fmtTokens(failed.input_tokens),
              output: fmtTokens(failed.output_tokens),
              cost: costLabel(failed.cost_basis, failed.total_cost ?? 0),
            })}
          </code>
        </Row>
      ) : null}
      {failed.unmeasured_call_count > 0 ? (
        <Row align="center" gap="normal" className="quiet-row">
          <span>{t("observability.usage.failedUnmeasured")}</span>
          <code>{fmtNum(failed.unmeasured_call_count)}</code>
        </Row>
      ) : null}
      {failed.by_reason.map((row) => (
        <Row align="center" gap="normal" className="quiet-row" key={row.reason ?? "unknown"}>
          <span>{t(`observability.usage.failedReason.${row.reason ?? "unknown"}`)}</span>
          <code>{fmtNum(row.call_count)}</code>
        </Row>
      ))}
    </Grid>
  );
}

function UsageContent({ view }: { view: UsageViewOutput }) {
  const summary = view.summary;
  const failed = summary.failed_calls;
  const spent = shownCost(summary);
  return (
    <>
      <Grid columns="implicit" gap="0" className="metric-grid">
        <Metric
          label={t("observability.usage.costLabel")}
          value={spent.cost}
          secondLine={spent.subscription}
          detail={[
            t("observability.usage.costDetail", { calls: fmtNum(summary.model_call_count) }),
            spent.excluded,
          ].filter((part) => part !== undefined).join(" · ")}
        />
        <Metric
          label={t("observability.usage.inputLabel")}
          value={fmtTokens(summary.total_input_tokens)}
          detail={t("observability.usage.inputDetail", {
            uncached: fmtTokens(summary.total_uncached_input_tokens),
            writes: fmtTokens(summary.total_cache_write_input_tokens),
          })}
        />
        <Metric
          label={t("observability.usage.outputLabel")}
          value={fmtTokens(summary.total_output_tokens)}
        />
        <Metric
          label={t("observability.usage.cacheHitLabel")}
          value={fmtPercent(summary.cache_hit_rate)}
          detail={t("observability.usage.cacheHitDetail", {
            cached: fmtTokens(summary.total_cached_input_tokens),
            writes: fmtTokens(summary.total_cache_write_input_tokens),
          })}
        />
      </Grid>
      {failed !== undefined && failed.call_count > 0 ? <FailedCalls failed={failed} /> : null}
      <Grid columns="single" gap="tight" className="observability-subpanel">
        <Cluster gap="normal" className="panel-title">
          <ChartLine size={16} />
          <h3>{t("observability.usage.historyTitle")}</h3>
          <Text as="small" role="metadata" className="observability-usage-window">
            {t("observability.usage.historyWindow")}
          </Text>
        </Cluster>
        {view.history.some(
          (bucket) => bucket.input_tokens + bucket.output_tokens > 0,
        ) ? (
          <TokenHistory buckets={view.history} />
        ) : (
          <SurfaceEmptyState
            body={t("observability.usage.historyEmptyDetail")}
            icon={<Database aria-hidden="true" size={20} />}
            title={t("observability.usage.historyEmptyTitle")}
          />
        )}
      </Grid>
      <Grid columns="single" gap="tight" className="observability-subpanel">
        <Cluster gap="normal" className="panel-title">
          <Gauge size={16} />
          <h3>{t("observability.usage.byModelTitle")}</h3>
        </Cluster>
        {view.by_model.length ? (
          <>
            <ModelUsageRows rows={view.by_model.slice(0, MODEL_ROWS_SHOWN)} />
            {view.by_model.length <= MODEL_ROWS_SHOWN ? null : (
              <ListDisclosure count={view.by_model.length - MODEL_ROWS_SHOWN}>
                <ModelUsageRows rows={view.by_model.slice(MODEL_ROWS_SHOWN)} />
              </ListDisclosure>
            )}
          </>
        ) : (
          <SurfaceEmptyState
            body={t("observability.usage.byModelEmptyDetail")}
            icon={<Database aria-hidden="true" size={20} />}
            title={t("observability.usage.byModelEmptyTitle")}
          />
        )}
      </Grid>
    </>
  );
}

// Cost is real and is not a health signal, so it opens on demand rather than
// occupying the answer to "is anything wrong".
export function UsagePanel({ scope }: { scope: { contextId: string | null; inferenceId: string | null } }) {
  const query = useUsageQuery(scope);
  const spent = query.data === undefined ? undefined : shownCost(query.data.summary);
  return (
    <DisclosurePanel
      className="observability-panel-surface"
      summary={
        <Inline as="span" align="baseline" gap="normal" wrap="wrap" className="observability-disclosure-summary">
          <Coins size={16} />
          <strong>{t("observability.usage.title")}</strong>
          <small>
            {query.data === undefined || spent === undefined
              ? ""
              : t("observability.usage.summaryNote", {
                  cost: spent.cost,
                  hit: fmtPercent(query.data.summary.cache_hit_rate),
                })}
            {[spent?.subscription, spent?.excluded].map((line) => line === undefined ? null : <Fragment key={line}><br />{line}</Fragment>)}
          </small>
        </Inline>
      }
    >
      <PanelBody query={query}>{(view) => <UsageContent view={view} />}</PanelBody>
    </DisclosurePanel>
  );
}
