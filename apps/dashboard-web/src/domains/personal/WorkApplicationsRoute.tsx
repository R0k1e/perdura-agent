import { useEffect, useState } from "react";
import { Browsers } from "@phosphor-icons/react";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { DashboardFrame } from "@/dashboard/DashboardFrame";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { Cluster, Stack, Text } from "@/primitives/StyleUtilities";
import { Select } from "@/primitives/Select";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { ContextQueryView, SourceUnavailable } from "./ContextQueryView";
import { CreateApplicationRequest } from "./CreateApplicationRequest";
import { useContextApplicationsQuery } from "./contextQueries";
import { useMarkSeen } from "./useMarkSeen";

/**
 * The Work's applications, the selected one rendered in place so its own state
 * is what the tab shows; a dropdown switches between them. An unavailable
 * application states its recorded reason where it would have rendered.
 */
export function WorkApplicationsRoute({ target, applicationId, onNavigate }: {
  target: ContextTarget;
  applicationId: string | null;
  onNavigate: (target: ContextTarget, page: ContextPage, focus: ContextFocus | null) => void;
}) {
  const [creating, setCreating] = useState(false);
  const { api } = useConnectionApi(target.connectionId);
  const query = useContextApplicationsQuery(api, target);
  const markSeen = useMarkSeen(api, target.connectionId);
  const shown = query.data === undefined ? undefined : applicationId === null ? query.data.items[0] : query.data.items.find((item) => item.id === applicationId);
  useEffect(() => { if (shown !== undefined) markSeen(shown.context_id, "application", shown.id, shown.content_revision); }, [markSeen, shown]);
  if (api === null) return <SourceUnavailable />;
  const create = target.inferenceId !== null ? null : <Button variant="secondary" size="sm" onClick={() => setCreating(true)}>{t("personal.newApplication")}</Button>;
  return <Stack gap="loose" className="personal-application-document">
    {creating && target.inferenceId === null ? <CreateApplicationRequest api={api} target={target} onClose={() => setCreating(false)} onNavigate={onNavigate} /> : null}
    <ContextQueryView connectionId={target.connectionId} query={query}>{(applications) => {
      const application = applicationId === null ? applications.items[0] : applications.items.find((item) => item.id === applicationId);
      if (applications.items.length === 0) return <SurfaceEmptyState icon={<Browsers aria-hidden="true" size={24} />} title={t("personal.noApplications")} body={t("personal.noApplicationsBody")} action={create ?? undefined} />;
      return <>
        <Cluster wrap="nowrap" gap="normal" className="personal-application-bar">
          {applications.items.length > 1
            ? <div className="personal-application-select"><Select ariaLabel={t("personal.views.applications")} placeholder={t("personal.views.applications")} emptyOptionsMessage={t("personal.noApplications")} value={application?.id ?? null}
              options={applications.items.map((item) => ({ value: item.id, label: item.title, description: item.unavailable_reason === null ? `${item.plugin_name} ${item.plugin_version}` : t("personal.applicationUnavailable") }))}
              onChange={(id) => onNavigate(target, "applications", { kind: "application", applicationId: id })} /></div>
            : <strong className="personal-application-title">{application?.title}</strong>}
          {application === undefined || application.unavailable_reason !== null ? null : <Text role="metadata" className="personal-application-plugin">{application.plugin_name} {application.plugin_version}</Text>}
          {create}
        </Cluster>
        {application === undefined ? <SurfaceEmptyState icon={<Browsers aria-hidden="true" size={24} />} title={t("personal.applicationUnavailable")} />
          : <DashboardFrame key={application.id} api={api} target={{ connectionId: target.connectionId, contextId: application.context_id, inferenceId: application.inference_id }}
            dashboardId={application.id} pluginName={application.plugin_name} contentRevision={application.content_revision} src={application.src} title={application.title} bridge={application.bridge}
            unavailable={application.unavailable_reason === null ? null : { reason: application.unavailable_reason }} />}
      </>;
    }}</ContextQueryView>
  </Stack>;
}
