import { Database } from "@phosphor-icons/react";
import type { UsageUnstablePrefixRowViewOutput } from "@/generated/ui/schemas";
import { providerDisplayName } from "@/domains/modelRegistry/subscriptionImport";
import { t } from "@/infra/i18n/t";
import { shortId } from "@/infra/shortId";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { ListDisclosure } from "@/primitives/ListDisclosure";
import { Grid, Row } from "@/primitives/StyleUtilities";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { fmtNum, fmtPercent } from "./SystemViewPrimitives";

const ROWS_SHOWN = 6;

export function PrefixStabilityPanel({ rows }: { rows: readonly UsageUnstablePrefixRowViewOutput[] }) {
  const title = t("observability.prefixStability.heading");
  const list = (start: number, end?: number) => <Grid columns="single" gap="normal">
    {rows.slice(start, end).map(row => (
      <Row align="center" gap="normal" className="quiet-row" key={`${row.context_id}:${row.run_id}`}>
        <span>
          {t("observability.prefixStability.rowLabel", { contextId: shortId(row.context_id), runId: shortId(row.run_id) })}
          <small>{t("observability.prefixStability.rowDetail", {
            provider: row.provider ? providerDisplayName(row.provider) : t("observability.usage.unknownModel"),
            model: row.model_name || t("observability.usage.unknownModel"),
          })}</small>
        </span>
        <code>{t("observability.prefixStability.rowValue", {
          fingerprints: fmtNum(row.stable_prefix_fingerprint_count),
          hit: fmtPercent(row.cache_hit_rate),
        })}</code>
      </Row>
    ))}
  </Grid>;

  return <DisclosurePanel summary={
    <Grid as="span" columns="single" gap="tight" className="observability-disclosure-copy">
      <span className="kicker">{t("observability.prefixStability.kicker")}</span>
      <strong>{title}</strong>
      <small>{t("observability.prefixStability.subtitle")}</small>
    </Grid>
  }>
    <Grid columns="single" gap="normal">
      {rows.length ? list(0, ROWS_SHOWN) : (
        <SurfaceEmptyState
          body={t("observability.prefixStability.emptyDetail")}
          icon={<Database aria-hidden="true" size={20} />}
          title={t("observability.prefixStability.emptyTitle")}
        />
      )}
      {rows.length <= ROWS_SHOWN ? null : <ListDisclosure count={rows.length - ROWS_SHOWN}>{list(ROWS_SHOWN)}</ListDisclosure>}
    </Grid>
  </DisclosurePanel>;
}
