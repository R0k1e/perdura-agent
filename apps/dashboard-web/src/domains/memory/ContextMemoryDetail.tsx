import { Cluster, Grid } from "@/primitives/StyleUtilities";
import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { MarkdownBlock } from "@/primitives/MarkdownBlock";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { t } from "@/infra/i18n/t";
import { resolveRelativeFilePath } from "@/domains/files/fileLinks";
import { useContextMemoryConceptQuery } from "./contextMemoryQueries";

/** One Context concept: its body, recorded status and writer. */
function parentDirectoryOf(path: string): string {
  const lastSeparator = path.lastIndexOf("/");
  return lastSeparator === -1 ? "" : path.slice(0, lastSeparator);
}

export function ContextMemoryConceptDetail({
  target,
  onOpenConcept,
  path,
}: {
  target: ContextTarget;
  onOpenConcept?: (path: string) => void;
  path: string;
}) {
  const { api } = useConnectionApi(target.connectionId);
  const concept = useContextMemoryConceptQuery(api, target, path);
  if (concept.isPending) {
    return <LoadingIndicator layout="block" size="lg" label={t("app.router.pendingLabel")} />;
  }
  if (concept.isError) {
    return <FailureNote failure={concept.error} />;
  }
  const view = concept.data;
  const writtenAt =
    view.generated_at === null || view.generated_at === undefined
      ? null
      : Date.parse(view.generated_at) / 1000;
  // The same shape as a file's own detail: what it is for, then one meta row,
  // then the document itself.
  return (
    <div>
      {view.description === "" ? null : <p>{view.description}</p>}
      <Cluster align="baseline" className="perdura-text-metadata files-content-meta">
        {view.markers.map((marker) => (
          <span className="files-content-meta-item" key={marker}>
            [{marker}]
          </span>
        ))}
        {view.generated_by === null || view.generated_by === undefined ? null : (
          <span className="files-content-meta-item">
            {t("personal.memoryWrittenBy", { writer: view.generated_by })}
          </span>
        )}
        {writtenAt === null ? null : <span className="files-content-meta-item">{t("personal.memoryWrittenAt", { instant: formatAbsoluteInstant(writtenAt) })}</span>}
      </Cluster>
      <Grid columns="single" gap="0" className="files-content">
        <MarkdownBlock
          className="data-plane-markdown"
          onInternalLink={
            onOpenConcept === undefined
              ? undefined
              : (href) =>
                  onOpenConcept(resolveRelativeFilePath(parentDirectoryOf(path), href, ""))
          }
          sourceToggle
          text={view.content}
        />
      </Grid>
    </div>
  );
}
