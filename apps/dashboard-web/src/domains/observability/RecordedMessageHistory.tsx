import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { queryKeys } from "@/infra/query/keys";
import { useInfiniteQuery } from "@tanstack/react-query";
import { dashboardContextMessageHistory, dashboardInstanceMessageHistory } from "@/generated/ui/client";
import { useConnectionApi } from "@/app/useConnectionApi";
import { requireApiClient } from "@/infra/platform/apiClient";
import { ContextQueryView } from "@/domains/personal/ContextQueryView";
import { CodeBlock } from "@/primitives/CodeBlock";
import { Button } from "@/primitives/Button";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { ProductSection } from "@/shell/ProductPage";
import { t } from "@/infra/i18n/t";

export function RecordedMessageHistory({ connectionId, contextId }: { connectionId: string; contextId: string | null }) {
  const { api } = useConnectionApi(connectionId);
  const query = useInfiniteQuery({
    queryKey: queryKeys.recordedMessageHistory(connectionId, contextId),
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => {
      const client = requireApiClient(api, "recordedMessageHistory");
      const params = { after_position: pageParam, limit: 50 };
      return contextId === null ? dashboardInstanceMessageHistory(params, { signal }, client.fetch) : dashboardContextMessageHistory(contextId, params, { signal }, client.fetch);
    },
    getNextPageParam: (page) => page.next_after_position ?? undefined,
    enabled: api !== null,
  });
  return <div className="recorded-message-history"><ProductSection title={t("personal.recordedMessages")} metadata={contextId ?? t("plugins.scope.instance")}><ContextQueryView connectionId={connectionId} query={query}>{(history) => <>
    {history.pages.every((page) => page.records.length === 0) ? <SurfaceEmptyState icon={null} title={t("personal.noRecordedMessages")} /> : history.pages.flatMap((page) => page.records).map((record) => <DisclosurePanel key={record.message_id} summary={<span>{record.position} · {record.message_name} · <code>{record.message_id}</code></span>}><CodeBlock language="json" code={JSON.stringify(record, null, 2)} /></DisclosurePanel>)}
    {query.isFetchNextPageError ? <FailureNote failure={query.error} /> : null}
    {query.hasNextPage ? <Button variant="secondary" disabled={query.isFetchingNextPage} onClick={() => { void query.fetchNextPage(); }}>{t("personal.loadMoreRecords")}</Button> : null}
  </>}</ContextQueryView></ProductSection></div>;
}
