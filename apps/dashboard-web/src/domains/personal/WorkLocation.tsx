import { readWorkspaceHistoryState } from "@/app/workspaceUrlState";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { viewWorkspaceTitle, useContextDetailQuery } from "./contextQueries";
import { LocationPath, type LocationCrumb } from "./WorkPageLayout";

/**
 * The top bar's path for a Work page: the Work directory, then — for a Run or
 * a plan item shown as its own page — the Work. The page's own subject is its
 * head and is not repeated here.
 */
export function WorkLocation({ target, focus, label, onOpenDirectory, onNavigate }: {
  target: ContextTarget;
  focus: ContextFocus | null;
  label: string;
  onOpenDirectory: () => void;
  onNavigate: (target: ContextTarget, page: ContextPage) => void;
}) {
  const { api } = useConnectionApi(target.connectionId);
  const live = { ...target, inferenceId: null };
  const detail = useContextDetailQuery(api, live);
  const crumbs: LocationCrumb[] = [{ label, onOpen: onOpenDirectory }];
  if (target.inferenceId !== null || focus?.kind === "work_item") crumbs.push({ label: viewWorkspaceTitle(detail.data), onOpen: () => {
    if (target.inferenceId !== null && readWorkspaceHistoryState()?.inferencePageFromPreview) window.history.back();
    else onNavigate(live, target.inferenceId === null ? "progress" : "records");
  } });
  return <LocationPath crumbs={crumbs} />;
}
