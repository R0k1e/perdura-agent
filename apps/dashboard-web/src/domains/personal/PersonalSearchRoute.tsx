import { Grid, Stack, Text } from "@/primitives/StyleUtilities";
import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { searchUiApiV1SearchGet } from "@/generated/ui/client";
import type { DashboardSearchUnavailableContextOutput, DashboardSearchViewOutput } from "@/generated/ui/schemas";
import { queryKeys } from "@/infra/query/keys";
import { requireApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { MagnifyingGlass } from "@phosphor-icons/react";
import { ContextQueryView, SourceUnavailable } from "./ContextQueryView";
import { ContextUnavailableCause } from "./ContextUnavailableCause";
import { useContextTitle } from "./contextQueries";
import { PersonalSearch } from "./PersonalSearch";

const VISIBLE_HITS = 3;
type SearchView = DashboardSearchViewOutput;
type Hit = { at: number | null; context_id: string };

/** Why search could not read one Context, with everything the Host knows about it. */
function SearchUnavailable({ connectionId, item }: { connectionId: string; item: DashboardSearchUnavailableContextOutput }) {
  const title = useContextTitle();
  const workspace = item.title ?? title(connectionId, item.context_id);
  if (item.cause !== null && item.unavailable_context_id !== null) {
    return <ContextUnavailableCause connectionId={connectionId} contextId={item.context_id} observedTitle={item.title} owner={{ contextId: item.unavailable_context_id, cause: item.cause, failure: item.failure, plugins: item.plugins }} />;
  }
  return <p className="context-unavailable-cause">{t(item.opening ? "personal.searchOpening" : "personal.searchUnavailableNow", { workspace })}</p>;
}

const planStates = { ready: "personal.planState.ready", active: "personal.planState.active", completed: "personal.planState.done", cancelled: "personal.planState.cancelled" } as const;

/** Marks each case-insensitive occurrence of `query` in `text`. */
function highlighted(text: string, query: string): ReactNode {
  const folded = text.toLocaleLowerCase();
  const needle = query.toLocaleLowerCase();
  // Lower-casing that changes a string's length cannot be mapped back onto it.
  if (needle === "" || folded.length !== text.length) return text;
  const parts: ReactNode[] = [];
  let from = 0;
  for (let at = folded.indexOf(needle); at >= 0; at = folded.indexOf(needle, from)) {
    parts.push(text.slice(from, at), <mark className="personal-search-match" key={at}>{text.slice(at, at + needle.length)}</mark>);
    from = at + needle.length;
  }
  parts.push(text.slice(from));
  return parts;
}

function SearchGroup<Item extends Hit>({ title, hits, render }: { title: string; hits: readonly Item[]; render: (hit: Item) => ReactNode }) {
  const [expanded, setExpanded] = useState(false);
  if (hits.length === 0) return null;
  const hidden = hits.length - VISIBLE_HITS;
  return <section className="personal-search-group" aria-label={title}>
    <h3><span>{title}</span><span>{hits.length}</span></h3>
    {(expanded ? hits : hits.slice(0, VISIBLE_HITS)).map(render)}
    {expanded || hidden <= 0 ? null : <Button variant="link" size="sm" className="personal-search-more" onClick={() => setExpanded(true)}>{t("personal.searchShowMore", { count: hidden })}</Button>}
  </section>;
}

function SearchRow({ title, tag, at, excerpt, metadata, onOpen }: { title: ReactNode; tag?: string; at: number | null; excerpt?: ReactNode; metadata: ReactNode; onOpen: () => void }) {
  return <Grid as={Button} columns="single" gap="tight" className="personal-record-row" variant="row" onClick={(event: { currentTarget: HTMLElement }) => { event.currentTarget.focus({ preventScroll: true }); onOpen(); }}>
    <span className="personal-search-result-head"><strong className="personal-search-result-title"><Text truncate>{title}</Text>{tag === undefined ? null : <Text role="tag" className="personal-search-delivered">{tag}</Text>}</strong>{at === null ? null : <Text as="small" role="metadata" className="personal-search-result-time">{formatAbsoluteInstant(at)}</Text>}</span>
    {excerpt === undefined ? null : <span className="personal-search-excerpt">{excerpt}</span>}
    <Text as="small" role="metadata" className="personal-search-result-meta">{metadata}</Text>
  </Grid>;
}

function metadata(...parts: (string | null | undefined)[]): string {
  return parts.filter((part) => part !== null && part !== undefined && part !== "").join(" · ");
}

export function PersonalSearchRoute() {
  const { api, connectionId } = useConnectionApi(null);
  const searchOpen = useWorkspaceStore((state) => state.searchOpen);
  const query = useWorkspaceStore((state) => state.searchQuery);
  const { search, closeSearch, openContext } = useWorkspaceNavigation();
  // Opening Search again must read current results. An indefinite stale time
  // would keep the previous snapshot for the same query.
  const results = useQuery({ queryKey: queryKeys.contextSearch(connectionId ?? "none", query, null), queryFn: ({ signal }) => searchUiApiV1SearchGet({ q: query }, { signal }, requireApiClient(api, "contextSearch").fetch), enabled: searchOpen && api !== null && connectionId !== null && query !== "", staleTime: 0, refetchOnWindowFocus: false });
  const submitSearch = (next: string) => {
    if (next === query) {
      if (next !== "") void results.refetch();
      return;
    }
    search(next);
  };
  const owner = (hit: Hit) => ({ connectionId: connectionId ?? "", contextId: hit.context_id, inferenceId: null });
  const home = t("personal.navigation.home");
  // The groups remount per answered query so each opens collapsed again.
  const groups = (data: SearchView, needle: string) => <div className="personal-search-results" key={needle}>
    <SearchGroup title={t("personal.searchGroups.workspaces")} hits={data.workspaces} render={(hit) => <SearchRow key={hit.context_id} title={highlighted(hit.title, needle)} at={hit.at} excerpt={hit.instructions === null ? undefined : highlighted(hit.instructions, needle)} metadata={t("personal.searchWorkItemCount", { count: hit.work_item_count })} onOpen={() => openContext(owner(hit), "progress")} />} />
    <SearchGroup title={t("personal.searchGroups.workItems")} hits={data.work_items} render={(hit) => <SearchRow key={`${hit.context_id}:${hit.work_item_id}`} title={highlighted(hit.title, needle)} at={hit.at} metadata={metadata(hit.workspace_title ?? home, t(planStates[hit.phase]))} onOpen={() => openContext(owner(hit), "progress", { kind: "work_item", workItemId: hit.work_item_id })} />} />
    <SearchGroup title={t("personal.searchGroups.messages")} hits={data.messages} render={(hit) => <SearchRow key={hit.message_id} title={hit.sender === "person" ? t("chat.channelThread.you") : hit.sender === "agent" && hit.conversation_title !== null ? t("personal.personalAgent") : hit.sender_name} at={hit.at} excerpt={highlighted(hit.excerpt, needle)} metadata={hit.conversation_title ?? t("personal.searchHomeConversation")} onOpen={() => openContext(owner(hit), "conversation", { kind: "message", channelId: hit.channel_id, messageId: hit.message_id })} />} />
    <SearchGroup title={t("personal.searchGroups.files")} hits={data.files} render={(hit) => {
      const directory = hit.path.includes("/") ? `${hit.path.slice(0, hit.path.lastIndexOf("/"))}/` : null;
      const open = () => {
        if (hit.delivered_result_id !== null) openContext(owner(hit), "progress", { kind: "submission", submissionId: hit.delivered_result_id });
        else if (hit.root !== null) openContext(owner(hit), "files", { kind: "file", root: hit.root, path: hit.path });
      };
      return <SearchRow key={`${hit.context_id}:${hit.root ?? ""}:${hit.path}`} title={highlighted(hit.name, needle)} tag={hit.delivered_result_id === null ? undefined : t("personal.searchDelivered")} at={hit.at} metadata={metadata(hit.workspace_title ?? home, hit.root === null ? null : t(`personal.fileRoots.${hit.root}`), directory)} onOpen={open} />;
    }} />
  </div>;
  return <PersonalSearch open={searchOpen} onClose={closeSearch} query={query} onSearch={submitSearch}>
    {api === null || connectionId === null ? <SourceUnavailable /> : <ContextQueryView connectionId={connectionId} query={results}>{(data) => {
      const hasNotice = data.incomplete || data.truncated || data.unavailable.length > 0;
      const notices = hasNotice ? <>{data.incomplete ? <p role="status">{t("personal.searchIncomplete")}</p> : null}{data.truncated ? <p role="status">{t("personal.searchTruncated")}</p> : null}{data.unavailable.length === 0 ? null : <Stack gap="tight" role="status" className="personal-search-unavailable"><p>{t("personal.searchUnavailable", { count: data.unavailable.length })}</p>{data.unavailable.map(item => <SearchUnavailable key={item.context_id} connectionId={connectionId} item={item} />)}</Stack>}</> : null;
      const total = data.workspaces.length + data.work_items.length + data.messages.length + data.files.length;
      if (total === 0) return <SurfaceEmptyState icon={<MagnifyingGlass aria-hidden="true" size={24} />} title={t(data.incomplete || data.unavailable.length > 0 ? "personal.searchEmptyPartial" : "personal.searchEmpty")} body={t("personal.searchEmptyBody")} action={notices ?? undefined} />;
      return <>{notices}{groups(data, data.query)}</>;
    }}</ContextQueryView>}
  </PersonalSearch>;
}
