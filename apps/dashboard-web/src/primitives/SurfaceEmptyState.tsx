import { Grid, Row } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";

export function SurfaceEmptyState({
  action,
  body,
  icon,
  title,
}: {
  // A recovery the reader can take from right here — clearing the filters
  // that produced this emptiness, for instance. Optional: most empty states
  // are terminal (nothing to do but wait or navigate elsewhere), and those
  // render no action at all rather than an empty footer.
  action?: ReactNode;
  body?: string;
  icon: ReactNode;
  title: string;
}) {
  return (
    <Grid columns="implicit" gap="normal" className="surface-empty-state">
      <Grid as="span" columns="implicit" aria-hidden="true" className="surface-empty-state__icon">
        {icon}
      </Grid>
      <strong>{title}</strong>
      {body === undefined ? null : <p>{body}</p>}
      {action === undefined ? null : (
        <Row gap="normal" justify="center" wrap="wrap" className="surface-empty-state__action">{action}</Row>
      )}
    </Grid>
  );
}
