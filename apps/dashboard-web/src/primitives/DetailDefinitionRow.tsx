import { Grid } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";

/** One labelled fact in a detail pane: what it is, and what it says. */
export function DetailDefinitionRow({
  label,
  value,
}: {
  label: string;
  value: ReactNode;
}) {
  return (
    <Grid columns="implicit" gap="tight" className="detail-definition-row">
      <span>{label}</span>
      <strong>{value}</strong>
    </Grid>
  );
}
