import type { ApiClient } from "@/infra/platform/apiClient";
import { useContextAttentionQuery, useWorkspaceApplicationsQuery } from "./contextQueries";

export type NavigationMarks = Readonly<{ home: boolean; results: boolean; apps: boolean }>;

/**
 * Home marks pending decisions. Receipts and Applications mark a
 * version the person has not opened. The Instance keeps what was opened, so the
 * desktop and the phone mark the same rows.
 */
export function useNavigationMarks(api: ApiClient | null, connectionId: string | null): NavigationMarks {
  const attention = useContextAttentionQuery(api, connectionId);
  const applications = useWorkspaceApplicationsQuery(api, connectionId);
  return {
    home: (attention.data?.pending_requests.length ?? 0) > 0,
    results: attention.data?.submissions.some((submission) => submission.unseen) ?? false,
    apps: applications.data?.items.some((application) => application.unseen) ?? false,
  };
}
