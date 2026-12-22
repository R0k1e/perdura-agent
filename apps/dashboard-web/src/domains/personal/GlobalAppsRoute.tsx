import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { Browsers } from "@phosphor-icons/react";
import { PageHead } from "@/shell/PageHead";
import { ProductPage } from "@/shell/ProductPage";
import { ContextQueryView, SourceUnavailable } from "./ContextQueryView";
import { useWorkspaceApplicationsQuery } from "./contextQueries";

/**
 * The apps Personal and every open workspace own. Each row names the app and its
 * owner and opens the app as its own page.
 */
export function GlobalAppsRoute() {
  const { api, connectionId } = useConnectionApi(null);
  const query = useWorkspaceApplicationsQuery(api, connectionId);
  const { openApp } = useWorkspaceNavigation();
  return <ProductPage className="personal-global-apps"><PageHead title={t("personal.apps.title")} status={null}><Text as="p" role="prose" tone="secondary" className="personal-page-description">{t("personal.apps.description")}</Text></PageHead>{api === null || connectionId === null ? <SourceUnavailable /> : <ContextQueryView connectionId={connectionId} aggregate query={query}>{(applications) => {
    const unavailable = applications.sources.filter((source) => source.availability === "unavailable");
    const owner = (contextId: string) => { const source = applications.sources.find((item) => item.context_id === contextId); return source?.title ?? t("personal.unknownWorkSource"); };
    return <Grid columns="implicit" gap="loose" className="product-section-body">
      {unavailable.length === 0 ? null : <p role="status">{t("personal.partialResults", { count: unavailable.length })}</p>}
      {applications.items.length === 0 ? <SurfaceEmptyState icon={<Browsers aria-hidden="true" size={24} />} title={t("personal.apps.emptyTitle")} body={t("personal.apps.emptyBody")} /> : <Grid columns="implicit" gap="loose" className="personal-submission-list">{applications.items.map((application) => <Row as="article" align="center" gap="loose" key={application.id} className="personal-submission-row">
        <Grid columns="implicit" gap="tight" className="personal-submission-content">
          <Button variant="row" className="personal-submission-title" aria-label={t("personal.apps.open", { name: application.title })} onClick={() => openApp({ connectionId, contextId: application.context_id, inferenceId: null }, application.id)}><strong>{application.title}</strong></Button>
          <Text role="metadata" truncate className="personal-submission-source">{owner(application.context_id)}</Text>
        </Grid>
      </Row>)}</Grid>}
    </Grid>;
  }}</ContextQueryView>}</ProductPage>;
}
