import { lazy, Suspense, type ReactNode } from "react";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { useQuery } from "@tanstack/react-query";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { hasContextDetailOverlay } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { contextResourceUiApiV1ContextsContextIdResourcesResourceIdGet } from "@/generated/ui/client";
import { ContextEventDetail } from "@/domains/events/ContextEventDetail";
import { FileBlobContent } from "@/domains/files/FileBlobContent";
import { FileDownloadLink } from "@/domains/files/FileDownloadLink";
const ContextMemoryConceptDetail = lazy(() => import("@/domains/memory/ContextMemoryDetail").then((module) => ({ default: module.ContextMemoryConceptDetail })));
const CodeRunDetailDialog = lazy(() => import("@/domains/workbench/CodeRunDetailDialog").then((module) => ({ default: module.CodeRunDetailDialog })));
import { requireApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { queryKeys } from "@/infra/query/keys";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { ContextQueryView, SourceUnavailable } from "./ContextQueryView";
import type { ReceiptTarget } from "./receiptStore";
import { ReceiptDialog } from "./ReceiptDialog";
import { WorkSubmissionDialog } from "./WorkCollectionRoutes";
import { ContextNamespacePanel } from "@/domains/workbench/ContextNamespace";
import { ContextWorkItemDetail } from "@/domains/workbench/ContextWorkItemDetail";
import { ContextExportAccess } from "@/domains/resources/ContextExportAccess";


type Navigate = (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;

export function ContextDetailLayer({ target, focus, onNavigate, onClose, headerActions }: { target: ContextTarget; page: ContextPage; focus: ContextFocus | null; onNavigate: Navigate; onClose?: () => void; headerActions?: ReactNode }) {
  const { commitWorkspaceSnapshot, focusContext, goBack, hasReturnableFocus, snapshotFromWorkspace } = useWorkspaceNavigation();
  const close = onClose ?? (() => { if (hasReturnableFocus()) goBack(); else focusContext(null, "replace"); });
  if (!hasContextDetailOverlay(target, focus)) return null;
  if (focus?.kind === "code_run" && focus.binding !== undefined) {
    return <NamespaceDetail target={target} focus={focus} onNavigate={onNavigate} onClose={close} headerActions={headerActions} />;
  }
  if (focus?.kind === "code_run") {
    // Moving to another CodeRun replaces where the dialog points rather than adding history, so
    // one close leaves the dialog however many CodeRuns were read in it.
    const selectCodeRun = (codeRunId: string, inferenceId: string | null) => {
      const current = snapshotFromWorkspace();
      if (current.preview?.focus.kind === "code_run") commitWorkspaceSnapshot({ ...current, preview: { target: { ...current.preview.target, inferenceId }, focus: { ...current.preview.focus, codeRunId } } }, "replace");
      else commitWorkspaceSnapshot({ ...current, contextTarget: current.contextTarget === null ? null : { ...current.contextTarget, inferenceId }, contextFocus: { ...focus, codeRunId } }, "replace");
    };
    return <Suspense fallback={<AppDialog open onClose={close} title={t("workbench.codeRun.heading")} heightTier="document"><LoadingIndicator layout="block" label={t("app.router.pendingLabel")} /></AppDialog>}><CodeRunDetailDialog key={JSON.stringify([target.connectionId, target.contextId])} target={target} codeRunId={focus.codeRunId} onNavigate={onNavigate} onClose={close} onSelectCodeRun={selectCodeRun} headerActions={headerActions} /></Suspense>;
  }
  if (focus?.kind === "memory" && target.inferenceId === null) return <AppDialog open headerActions={headerActions} onClose={close} title={focus.path} heightTier="document" peek><Suspense fallback={<LoadingIndicator layout="block" label={t("app.router.pendingLabel")} />}><ContextMemoryConceptDetail target={target} path={focus.path} onOpenConcept={(path) => onNavigate(target, "files", { kind: "memory", path })} /></Suspense></AppDialog>;
  if (focus?.kind === "event") return <ContextEventDetail key={JSON.stringify([target.contextId, focus.eventId, focus.activityId])} target={target} eventId={focus.eventId} activityId={focus.activityId} onNavigate={onNavigate} onClose={close} headerActions={headerActions} />;
  if (focus?.kind === "work_item") return <AppDialog open headerActions={headerActions} onClose={close} title={t("personal.plan")} heightTier="document" peek><ContextWorkItemDetail key={focus.workItemId} target={target} workItemId={focus.workItemId} onNavigate={onNavigate} /></AppDialog>;
  if (focus?.kind === "receipt") return <ContextReceiptPreview key={JSON.stringify([target.connectionId, target.contextId, focus.workItemId])} target={{ ...target, workItemId: focus.workItemId }} onClose={close} onNavigate={onNavigate} />;
  if (focus?.kind === "submission") return <WorkSubmissionDialog target={target} submissionId={focus.submissionId} onNavigate={onNavigate} onClose={close} />;

  if (focus?.kind === "resource") return <ContextResource target={target} resourceId={focus.resourceId} headerActions={headerActions} onClose={close} />;
  return null;
}

function NamespaceDetail({ target, focus, onNavigate, onClose, headerActions }: {
  target: ContextTarget;
  focus: Extract<ContextFocus, { kind: "code_run" }>;
  onNavigate: Navigate;
  onClose: () => void;
  headerActions?: ReactNode;
}) {
  const { api } = useConnectionApi(target.connectionId);
  return <AppDialog open headerActions={headerActions} onClose={onClose} title={focus.binding?.publicPath ?? focus.codeRunId} heightTier="document" peek>
    {api === null ? <SourceUnavailable /> : <ContextNamespacePanel api={api} target={target} codeRunId={focus.codeRunId} binding={focus.binding} onNavigate={onNavigate} embedded />}
  </AppDialog>;
}

function ContextReceiptPreview({ target, onClose, onNavigate }: { target: ReceiptTarget; onClose: () => void; onNavigate: Navigate }) {
  const { api } = useConnectionApi(target.connectionId);
  return <ReceiptDialog api={api} target={target} onClose={onClose} onNavigate={onNavigate} />;
}

function ContextResource({ target, resourceId, headerActions, onClose }: { target: ContextTarget; resourceId: string; headerActions?: ReactNode; onClose: () => void }) {
  const { api } = useConnectionApi(target.connectionId);
  const query = useQuery({ queryKey: queryKeys.contextResource(target.connectionId, target.contextId, resourceId), queryFn: ({ signal }) => contextResourceUiApiV1ContextsContextIdResourcesResourceIdGet(target.contextId, resourceId, { signal }, requireApiClient(api, "contextResource").fetch), enabled: api !== null });
  const actions = <>{query.data instanceof Blob ? <FileDownloadLink blob={query.data} name={resourceId.split("/").filter(Boolean).at(-1) ?? resourceId} /> : null}{headerActions}</>;
  return <AppDialog open headerActions={actions} onClose={onClose} title={resourceId.split("/").filter(Boolean).at(-1) ?? resourceId} heightTier="document" peek>
    {api === null ? <SourceUnavailable /> : <><ContextQueryView connectionId={target.connectionId} query={query}>{(blob) => <FileBlobContent key={resourceId} blob={blob} path={resourceId} />}</ContextQueryView><ContextExportAccess target={target} resourceId={resourceId} /></>}
  </AppDialog>;
}
