import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { ChartLine, Coins, Database, Gauge } from "@phosphor-icons/react";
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
import { PrefixStabilityPanel } from "./PrefixStabilityPanel";
import { useUsageQuery } from "./observabilityQueries";
import type {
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

function subscriptionLabel(usage: Pick<UsageViewOutput["summary"], "includes_subscription">): string | undefined {
  return usage.includes_subscription ? t("personal.receipt.total.subscription") : undefined;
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
    {rows.map((row) => (
      <Row align="center" gap="normal" className="quiet-row" key={`${row.provider}:${row.model_name}`}>
        <span>
          {t("observability.usage.byModelRowLabel", {
            provider: row.provider ? providerDisplayName(row.provider) : t("observability.usage.unknownModel"),
            model: row.model_name || t("observability.usage.unknownModel"),
          })}
        </span>
        <code>
          {t("observability.usage.byModelRowValue", {
            tokens: fmtTokens(row.total_input_tokens),
            cost: costLabel(row.cost_basis, row.total_cost),
          })}
          {subscriptionLabel(row) === undefined ? null : <><br />{subscriptionLabel(row)}</>}
        </code>
      </Row>
    ))}
  </Grid>;
}

function CacheByStepMode({ rows }: { rows: UsageViewOutput["by_step_mode"] }) {
  if (!rows?.length) return null;
  const rate = (value: number | null) =>
    value === null ? "—" : fmtPercent(value);
  return (
    <Grid columns="single" gap="tight" className="observability-subpanel">
      <Cluster gap="normal" className="panel-title">
        <Gauge size={16} />
        <h3>{t("observability.usage.byStepModeTitle")}</h3>
      </Cluster>
      <table className="usage-mode-table">
        <thead>
          <tr>
            <th scope="col">{t("observability.usage.stepModeColumn")}</th>
            <th scope="col">{t("observability.usage.inferenceCountColumn")}</th>
            <th scope="col">{t("observability.usage.cacheReadColumn")}</th>
            <th scope="col">{t("observability.usage.cacheWriteColumn")}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.mode}>
              <th scope="row">{t(`observability.usage.stepMode.${row.mode}`)}</th>
              <td>{fmtNum(row.inference_count)}</td>
              <td>{rate(row.cache_hit_rate)}</td>
              <td>{rate(row.cache_write_rate)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Grid>
  );
}

function UsageContent({ view }: { view: UsageViewOutput }) {
  const summary = view.summary;
  return (
    <>
      <Grid columns="implicit" gap="0" className="metric-grid">
        <Metric
          label={t("observability.usage.costLabel")}
          value={costLabel(summary.cost_basis, summary.total_cost)}
          secondLine={subscriptionLabel(summary)}
          detail={t("observability.usage.costDetail", {
            steps: fmtNum(summary.step_count),
          })}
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
      <CacheByStepMode rows={view.by_step_mode} />
      <PrefixStabilityPanel rows={view.unstable_prefixes} />
    </>
  );
}

// Cost is real and is not a health signal, so it opens on demand rather than
// occupying the answer to "is anything wrong".
export function UsagePanel({ scope }: { scope: { contextId: string | null; runId: string | null } }) {
  const query = useUsageQuery(scope);
  return (
    <DisclosurePanel
      className="observability-panel-surface"
      summary={
        <Inline as="span" align="baseline" gap="normal" wrap="wrap" className="observability-disclosure-summary">
          <Coins size={16} />
          <strong>{t("observability.usage.title")}</strong>
          <small>
            {query.data === undefined
              ? ""
              : t("observability.usage.summaryNote", {
                  cost: costLabel(query.data.summary.cost_basis, query.data.summary.total_cost),
                  hit: fmtPercent(query.data.summary.cache_hit_rate),
                })}
            {query.data === undefined || subscriptionLabel(query.data.summary) === undefined ? null : <><br />{subscriptionLabel(query.data.summary)}</>}
          </small>
        </Inline>
      }
    >
      <PanelBody query={query}>{(view) => <UsageContent view={view} />}</PanelBody>
    </DisclosurePanel>
  );
}
