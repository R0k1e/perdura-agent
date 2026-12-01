import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import type { ApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { SourceUnavailable, WorkPageLoading, type FailedRead } from "./ContextQueryView";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { ProductPage } from "@/shell/ProductPage";
import { HomeWorkspaces } from "./HomeWorkspaces";
import { WorkspaceBriefing } from "./WorkspaceBriefing";
import { useContextAttentionQuery, useContextProgressQuery, useContextDirectoryQuery } from "./contextQueries";
import { useHeldRead } from "@/infra/query/heldRead";

type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;

export function PersonalHomeRoute({ onNavigate }: { onNavigate: Navigate }) {
  const { api, connectionId } = useConnectionApi(null);
  return <ProductPage className="personal-home">
    {api === null || connectionId === null ? <SourceUnavailable /> : <HomeAttention api={api} connectionId={connectionId} onNavigate={onNavigate} />}
  </ProductPage>;
}

function HomeAttention({ api, connectionId, onNavigate }: { api: ApiClient; connectionId: string; onNavigate: Navigate }) {
  const attentionQuery = useContextAttentionQuery(api, connectionId);
  const directoryQuery = useContextDirectoryQuery(api, connectionId, true);
  const query = useHeldRead(attentionQuery), directory = useHeldRead(directoryQuery);
  const failures: FailedRead[] = [];
  for (const [read, source] of [[query, attentionQuery], [directory, directoryQuery]] as const) if (read.isError) failures.push({ failure: read.error, onRetry: () => { void source.refetch(); }, retrying: source.isFetching });
  if (failures.length === 0 && (directory.data === undefined || query.data === undefined)) {
    return <LoadingIndicator label={t("app.router.pendingLabel")} />;
  }
  return <HomeWorkspaces connectionId={connectionId} attention={query.data} directory={directory.data?.items ?? []} home={directory.data?.home ?? []} failures={failures} onNavigate={onNavigate} />;
}

export function WorkProgressRoute({ target, onNavigate }: { target: ContextTarget; onNavigate: Navigate }) {
  const { api } = useConnectionApi(target.connectionId);
  const progressQuery = useContextProgressQuery(api, target);
  const directoryQuery = useContextDirectoryQuery(api, target.connectionId);
  const query = useHeldRead(progressQuery), directory = useHeldRead(directoryQuery);

  if (api === null) return <SourceUnavailable />;
  if (query.data === undefined && query.isPending) return <WorkPageLoading title={t("personal.views.progress")} />;
  const failures: FailedRead[] = [];
  for (const [read, source] of [[query, progressQuery], [directory, directoryQuery]] as const) if (read.isError) failures.push({ failure: read.error, onRetry: () => { void source.refetch(); }, retrying: source.isFetching });
  return <WorkspaceBriefing api={api} target={target} progress={query.data} directory={directory.data?.items ?? []} failures={failures} onNavigate={onNavigate} />;
}
