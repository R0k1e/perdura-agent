import { useQuery } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { dashboardContextExports } from "@/generated/ui/client";
import { requireApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { SectionEmptyNote } from "@/primitives/SectionEmptyNote";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { ResourceAccess } from "./ResourceAccess";

export function ContextExportAccess({ target, resourceId }: { target: ContextTarget; resourceId: string }) {
  const { api } = useConnectionApi(target.connectionId);
  const query = useQuery({ queryKey: [...queryKeys.contextScope(target.connectionId, target.contextId), "exports"], queryFn: ({ signal }) => dashboardContextExports(target.contextId, { signal }, requireApiClient(api, "Context exports").fetch), enabled: api !== null && target.inferenceId === null });
  if (api === null) return <SourceUnavailable />;
  if (target.inferenceId !== null) return <SectionEmptyNote statement={t("personal.materials.liveExports")} />;
  return <ContextQueryView connectionId={target.connectionId} query={query}>{(document) => {
    const publication = document.exports.find((entry) => entry.context_id === target.contextId && entry.resource_id === resourceId);
    return publication === undefined ? null : <DisclosurePanel summary={t("personal.publicationAccess")}><ResourceAccess key={publication.export_id} target={target} resource={{ kind: "export", export: publication }} /></DisclosurePanel>;
  }}</ContextQueryView>;
}
