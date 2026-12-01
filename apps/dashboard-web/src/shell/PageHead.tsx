import type { ReactNode } from "react";
import { PageHeader, type PageHeadStatus } from "@/primitives/DashboardLayout";

export type { PageHeadStatus };

/**
 * The head every subject page shares: its title, one status line
 * `state — reason`, and one meta line. The location path above it belongs to
 * the top bar, so the head never repeats it.
 */
export function PageHead({ title, status, meta = [], actions, children }: {
  title: ReactNode;
  // Absent while the record that decides it is still loading.
  status: PageHeadStatus | null;
  meta?: readonly ReactNode[];
  actions?: ReactNode;
  children?: ReactNode;
}) {
  return <PageHeader title={title} status={status ?? undefined} metadata={meta} actions={actions}>{children}</PageHeader>;
}
