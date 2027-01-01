import { Cluster, Stack, Text } from "@/primitives/StyleUtilities";
import { ArrowLeft, ArrowUpRight, Browsers } from "@phosphor-icons/react";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { readWorkspaceHistoryState } from "@/app/workspaceUrlState";
import { DashboardFrame } from "@/dashboard/DashboardFrame";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { ContextQueryView, SourceUnavailable } from "./ContextQueryView";
import { useContextApplicationsQuery, useContextDetailQuery } from "./contextQueries";
import { useMarkSeen } from "./useMarkSeen";
import { useEffect } from "react";

/**
 * One workspace's app read on its own page: a slim header names the app and
 * its workspace, and the app fills the rest.
 */
export function AppPageRoute() {
  const target = useWorkspaceStore((state) => state.selectedContextTarget);
  const focus = useWorkspaceStore((state) => state.contextFocus);
  const { goBack, openCenter, openContext } = useWorkspaceNavigation();
  const { api } = useConnectionApi(target?.connectionId ?? null);
  const query = useContextApplicationsQuery(api, target);
  const workspace = useContextDetailQuery(api, target);
  const markSeen = useMarkSeen(api, target?.connectionId ?? null);
  const opened = focus?.kind === "application" ? query.data?.items.find((item) => item.id === focus.applicationId) : undefined;
  useEffect(() => { if (opened !== undefined) markSeen(opened.context_id, "application", opened.id, opened.content_revision); }, [markSeen, opened]);
  if (target === null || focus?.kind !== "application") return null;
  if (api === null) return <SourceUnavailable />;
  const application = query.data?.items.find((item) => item.id === focus.applicationId);
  return <Stack as="section" gap="0" className="app-page">
    <Cluster as="header" wrap="nowrap" gap="normal" className="app-page-head">
      <Button variant="icon" aria-label={t("personal.goBack")} onClick={() => { if (readWorkspaceHistoryState() !== null) goBack(); else openCenter("apps"); }}><ArrowLeft aria-hidden="true" size={18} /></Button>
      <Cluster wrap="nowrap" align="baseline" className="app-page-crumb">
        <h1>{application?.title ?? ""}</h1>
        <Text role="metadata" truncate className="app-page-workspace">{workspace.data?.title ?? ""}</Text>
        <Button variant="link" size="sm" onClick={() => openContext(target, "progress")}>{t("personal.goToWorkspace")}<ArrowUpRight aria-hidden="true" size={13} /></Button>
      </Cluster>
    </Cluster>
    <Stack gap="0" className="app-page-body">
      <ContextQueryView connectionId={target.connectionId} query={query}>{() => application === undefined
        ? <SurfaceEmptyState icon={<Browsers aria-hidden="true" size={24} />} title={t("personal.applicationUnavailable")} />
        : <DashboardFrame key={application.id} api={api} target={{ connectionId: target.connectionId, contextId: application.context_id, inferenceId: application.inference_id }}
          dashboardId={application.id} pluginName={application.plugin_name} contentRevision={application.content_revision} src={application.src} title={application.title} bridge={application.bridge}
          unavailable={application.unavailable_reason === null ? null : { reason: application.unavailable_reason }} />}</ContextQueryView>
    </Stack>
  </Stack>;
}
