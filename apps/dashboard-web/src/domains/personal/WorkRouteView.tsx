import { useWorkspaceStore } from "@/app/workspaceStore";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { ContextTriggersRoute } from "@/domains/events/ContextTriggersRoute";
import { ContextFilesRoute } from "@/domains/files/ContextFilesRoute";
import { ContextSettingsRoute } from "@/domains/settings/ContextSettingsRoute";
import { ProductPage } from "@/shell/ProductPage";
import { WorkApplicationsRoute } from "./WorkApplicationsRoute";
import { WorkContextLayoutRoute } from "./WorkContextLayoutRoute";
import { WorkDirectoryRoute, WorkExecutionRoute } from "./WorkCollectionRoutes";
import { WorkProgressRoute } from "./PersonalProgressRoutes";
import { useConnectionApi } from "@/app/useConnectionApi";
import { ReceiptPage } from "./ReceiptDialog";
import { WorkHistoryRoute } from "./WorkHistoryRoute";

type Navigate = (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;

/**
 * A Work page with its tabs, or recorded execution evidence whose location
 * path is the top bar. Context details, a CodeRun among them, open in the shared
 * layer above whichever of these is showing.
 */
export function WorkRouteView() {
  const target = useWorkspaceStore((state) => state.selectedContextTarget);
  const page = useWorkspaceStore((state) => state.selectedContextPage);
  const focus = useWorkspaceStore((state) => state.contextFocus);
  const { openContext } = useWorkspaceNavigation();
  if (target === null) return <WorkDirectoryRoute connectionId={null} onNavigate={openContext} />;
  if (target.inferenceId === null && page === "records") return <WorkHistoryRoute target={target} focus={focus} onNavigate={openContext} />;
  if (target.inferenceId === null && focus?.kind === "receipt") return <WorkReceiptPage key={JSON.stringify([target.connectionId, target.contextId, focus.workItemId])} target={target} workItemId={focus.workItemId} onNavigate={openContext} />;
  if (target.inferenceId !== null) return <ProductPage><WorkDestination target={target} page={page} focus={focus} onNavigate={openContext} /></ProductPage>;
  return <WorkContextLayoutRoute target={target} page={page} onNavigate={openContext}><WorkDestination target={target} page={page} focus={focus} onNavigate={openContext} /></WorkContextLayoutRoute>;
}

function WorkReceiptPage({ target, workItemId, onNavigate }: { target: ContextTarget; workItemId: string; onNavigate: Navigate }) {
  const { api } = useConnectionApi(target.connectionId);
  return <ReceiptPage api={api} target={{ ...target, workItemId }} onNavigate={onNavigate} />;
}

function WorkDestination({ target, page, focus, onNavigate }: { target: ContextTarget; page: ContextPage; focus: ContextFocus | null; onNavigate: Navigate }) {
  switch (page) {
    case "progress":
    case "conversation": return <WorkProgressRoute target={target} onNavigate={onNavigate} />;
    case "applications": return <WorkApplicationsRoute target={target} applicationId={focus?.kind === "application" ? focus.applicationId : null} onNavigate={onNavigate} />;
    case "files": return <ContextFilesRoute target={target} focus={focus} onNavigate={onNavigate} />;
    case "triggers": return <ContextTriggersRoute target={target} onNavigate={onNavigate} />;
    case "settings": return <ContextSettingsRoute target={target} />;
    case "records": return <WorkExecutionRoute target={target} onNavigate={onNavigate} />;
  }
}
