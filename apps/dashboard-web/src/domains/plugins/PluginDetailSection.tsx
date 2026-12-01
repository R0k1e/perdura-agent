import { Grid } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { SectionHeading } from "@/primitives/DashboardLayout";

// One region shell for the Plugin detail page. Activation, Configuration, and
// Capabilities each used to write their own head — a bare heading, a flex row
// with a save slot, and a heading plus a bespoke pill — so the three regions of
// one page did not share a heading ladder or a rhythm.
//
// The head is flex, not grid: its action is optional, and a grid whose child
// count varies is exactly the defect this page is being repaired for. Content
// rows are grid; heads are not.
//
// A head states the region's name and nothing else. There is no slot for prose
// about what the region is, so no region can grow one: every sentence on this
// page has to be a fact about this package at this scope.
export function PluginDetailSection({
  action,
  children,
  className,
  headingId,
  title,
}: {
  action?: ReactNode;
  children: ReactNode;
  className?: string;
  headingId: string;
  title: string;
}) {
  return (
    <Grid as="section" columns="implicit" gap="normal"
      aria-labelledby={headingId}
      className={className === undefined ? "plugin-detail-section" : `plugin-detail-section ${className}`}
    >
      <SectionHeading actions={action} className="plugin-detail-section-head" headingId={headingId} level={3} title={title} />
      {children}
    </Grid>
  );
}
