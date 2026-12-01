import { Cluster, Grid, Text } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";

/**
 * A named run of rows inside one part. It is a marker, not a heading: the pane
 * carries exactly one heading level, and a group that shouted at the same size
 * as a card title is the inversion this surface had.
 */
export function StepBlock({
  className,
  label,
  children,
}: {
  className?: string;
  label: string;
  children: ReactNode;
}) {
  return (
    <Grid as="section" columns="implicit" gap="tight" className={className === undefined ? "step-block" : `step-block ${className}`}>
      <Cluster wrap="nowrap" align="baseline" gap="normal" className="step-block-head">
        <Text role="metadata" weight="regular" className="step-block-label">{label}</Text>
      </Cluster>
      {children}
    </Grid>
  );
}
