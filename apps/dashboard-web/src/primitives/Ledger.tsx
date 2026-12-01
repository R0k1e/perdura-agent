import { Grid, Text } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { LeafCard } from "@/primitives/LeafCard";

export function LedgerRow({
  className,
  marker,
  metadata,
  onClick,
  primary,
  selected,
}: {
  className: string;
  marker: ReactNode;
  metadata: ReactNode;
  onClick: () => void;
  primary: ReactNode;
  selected: boolean;
}) {
  return (
    <LeafCard
      as="button"
      className={`workbench-ledger-row ${className}`}
      contentClassName="workbench-ledger-row-content"
      onClick={onClick}
      selected={selected}
      type="button"
    >
      {marker}
      <Grid as="span" columns="implicit" className="workbench-ledger-primary">{primary}</Grid>
      <Text role="metadata" className="workbench-ledger-meta">{metadata}</Text>
    </LeafCard>
  );
}
