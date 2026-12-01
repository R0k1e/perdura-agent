import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { diagnosticText, diagnosticTitle } from "@/infra/i18n/systemLabels";
import { t } from "@/infra/i18n/t";
import type { DashboardHealthItemView } from "@/generated/ui/schemas";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { createContext, use, type ReactNode } from "react";

/**
 * What a surface adds inside one check's card, by check id: the evidence that
 * belongs to that check, such as the path it reads. Absent, cards show only the check.
 */
export const HealthItemExtrasContext = createContext<((itemId: string) => ReactNode) | null>(null);

const HEALTH_LINE_LIMIT = 160;

/**
 * A check's message, with a long raw output folded: one line to read, and all of
 * it a click away, because that output is what someone debugs from.
 */
function HealthMessage({ message }: { message: string }) {
  const firstLine = message.split("\n", 1)[0]?.trim() ?? "";
  if (firstLine === message.trim() && message.length <= HEALTH_LINE_LIMIT) return <span>{message}</span>;
  return <>
    <span>{firstLine.length > HEALTH_LINE_LIMIT ? `${firstLine.slice(0, HEALTH_LINE_LIMIT)}…` : firstLine}</span>
    <DisclosurePanel className="health-item-output" summary={t("primitives.healthOutput.fullOutput")}><pre>{message}</pre></DisclosurePanel>
  </>;
}

/**
 * Renders health checks so a failure is explainable wherever it surfaces: the
 * boot screen when the runtime never came up, and Settings when a configured
 * backend reports something other than ok. Hosts pass `className` to control
 * spacing; the item structure itself has one implementation.
 */
export function HealthItemList({
  className,
  items,
}: {
  className?: string;
  items: readonly DashboardHealthItemView[];
}) {
  const extras = use(HealthItemExtrasContext);
  if (items.length === 0) {
    return null;
  }

  return (
    <Grid columns="implicit" gap="normal" className={className === undefined ? "health-item-list" : `health-item-list ${className}`}>
      {items.map((item) => (
        <Grid columns="implicit" gap="tight" className={`surface-card health-item is-${item.status}`} key={item.id}>
          <Row align="baseline" gap="normal" justify="space-between" className="health-item-head">
            <strong>{diagnosticTitle(item.title)}</strong>
            <Text role="metadata" weight="regular" className={`health-item-status is-${item.status}`}>
              {t(`primitives.healthStatus.${item.status}`)}
            </Text>
          </Row>
          {item.code ? <code>{item.code}</code> : null}
          <HealthMessage message={diagnosticText(item.message)} />
          {item.guide ? <small>{diagnosticText(item.guide)}</small> : null}
          {extras?.(item.id)}
        </Grid>
      ))}
    </Grid>
  );
}
