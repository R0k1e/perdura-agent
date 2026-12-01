import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import type { DashboardMailboxItemView } from "@/generated/ui/schemas";
import type { ReactNode } from "react";
import { MessageView } from "./MessageView";
import { t } from "@/infra/i18n/t";

/**
 * What this Step was given to read: each Message as a card naming its sender,
 * kind and time over its text, opening to the parts the Agent read.
 */
export function StepDetailMailbox({
  available,
  items,
  state,
  summary,
}: {
  available: boolean;
  items: DashboardMailboxItemView[] | null;
  state: ReactNode;
  summary: string;
}) {
  const structuredUnavailable = available && items === null;
  return (
    <Grid as="section" columns="single" gap="tight" className="step-run-section step-mailbox">
      <Row as="h3" gap="normal" className="perdura-text-label perdura-text-semibold step-run-heading">
        {t("workbench.stepDetailInspector.mailboxHeading")}
        <small>{summary}</small>
      </Row>
      {state}
      {structuredUnavailable ? (
        <Text as="p" role="supporting" className="step-empty">
          {t("workbench.stepDetailInspector.structuredMailboxUnavailable")}
        </Text>
      ) : null}
      {available && items !== null && items.length > 0 ? (
        <Grid columns="single" gap="tight">
          {items.map((item) => (
            <MessageView
              displayAt={item.display_at}
              id={`mailbox-item-${item.index}`}
              key={item.index}
              message={item.message}
            />
          ))}
        </Grid>
      ) : null}
    </Grid>
  );
}
