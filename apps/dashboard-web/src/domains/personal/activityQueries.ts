import { useEffect, useMemo } from "react";
import { useInfiniteQuery, useQuery, useQueryClient, type QueryKey, type InfiniteData } from "@tanstack/react-query";
import type { ContextTarget, WorkHistorySelection } from "@/app/contextTarget";
import { dashboardActivityQuery, dashboardContextActivity } from "@/generated/ui/client";
import type { DashboardGlobalActivityCursorOutput, DashboardWorkActivityPageOutput } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { requireApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { shiftCivilDate, zonedMidnight } from "@/primitives/timeFormat";
import { activityIdentity } from "./activityLine";

type Range = WorkHistorySelection["range"];
type Filter = WorkHistorySelection["filter"];
type Item = DashboardWorkActivityPageOutput["items"][number];
const DAY_SECONDS = 86_400;

/** A page sequence retains its first recorded-time bound across continuations. */
export function rangeSince(range: Range, now: number = Date.now()): number | null {
  switch (range) {
    case "all": return null;
    case "today": { const day = new Date(now); day.setHours(0, 0, 0, 0); return day.getTime() / 1000; }
    case "week": return now / 1000 - 7 * DAY_SECONDS;
    case "month": return now / 1000 - 30 * DAY_SECONDS;
  }
}

/** Live hints update only the head; frozen older pages keep their original cursor. */
function useActivityPages<Cursor extends string | DashboardGlobalActivityCursorOutput, Page extends { items: Item[]; next_cursor?: Cursor | null }>(key: QueryKey, firstSince: () => number | null, enabled: boolean, read: (cursor: Cursor | null, since: number | null, signal: AbortSignal) => Promise<Page>) {
  const client = useQueryClient();
  type Snapshot = Page & { since: number | null };
  const headKey = [...key, "head"];
  const archiveKey = [...key, "retained"];
  const archive = useQuery<Snapshot[]>({ queryKey: archiveKey, queryFn: () => [], initialData: [], enabled: false });
  const head = useQuery({
    queryKey: headKey,
    queryFn: async ({ signal }) => {
      const previous = client.getQueryData<Snapshot>(headKey);
      const since = previous === undefined ? firstSince() : previous.since;
      const newest = await read(null, since, signal);
      if (previous === undefined) return { ...newest, since };
      const boundary = previous.items[0];
      const pages = [newest];
      let page = newest;
      // A reconnect can span several pages. Read only as far as the previous head.
      // A scheduled shell row can move. Keep reading to its previous position.
      const reached = (item: Item, anchor: Item) => anchor.kind === "event_fired" && anchor.spawn != null
        ? item.recorded_at < anchor.recorded_at || item.message_id === anchor.message_id && item.context_id === anchor.context_id
        : activityIdentity(item) === activityIdentity(anchor);
      while (boundary !== undefined && page.next_cursor != null && !page.items.some((item) => reached(item, boundary))) {
        page = await read(page.next_cursor, since, signal);
        pages.push(page);
      }
      const items = pages.flatMap((entry) => entry.items);
      const known = new Set(items.map(activityIdentity));
      const displaced = previous.items.filter((item) => !known.has(activityIdentity(item)));
      if (displaced.length > 0) client.setQueryData<Snapshot[]>(archiveKey, (retained = []) => [{ ...previous, items: displaced }, ...retained]);
      return { ...newest, items, since };
    },
    enabled,
  });
  type PageParam = { cursor: Cursor | null };
  const history = useInfiniteQuery<Snapshot, Error, InfiniteData<Snapshot, PageParam>, QueryKey, PageParam>({
    queryKey: [...key, "older"],
    staleTime: "static", refetchOnMount: false, refetchOnWindowFocus: false, refetchOnReconnect: false,
    initialPageParam: { cursor: null },
    queryFn: async ({ signal, pageParam }): Promise<Snapshot> => {
      if (head.data === undefined) throw new Error("Activity head is required to read older records");
      return pageParam.cursor === null ? head.data : { ...await read(pageParam.cursor, head.data.since, signal), since: head.data.since };
    },
    getNextPageParam: (page) => page.next_cursor == null ? undefined : { cursor: page.next_cursor },
    enabled: enabled && head.data !== undefined,
  });
  const data = useMemo(() => {
    if (head.data === undefined) return undefined;
    const seen = new Set<string>();
    const pages = [head.data, ...archive.data, ...(history.data?.pages.slice(1) ?? [])].map(page => ({
      ...page,
      items: page.items.filter(item => {
        if (item.kind !== "event_fired" || item.spawn == null) return true;
        const id = activityIdentity(item);
        if (seen.has(id)) return false;
        seen.add(id);
        return true;
      }),
    }));
    return { pages };
  }, [head.data, archive.data, history.data]);
  return {
    ...history,
    data,
    isPending: head.isPending,
    isPreparingPages: history.isPending,
    isSuccess: head.isSuccess,
    isError: head.isError || history.isError,
    error: head.error ?? history.error,
    refetch: head.refetch,
  };
}

/** The feed's bound: a picked span of local days, else its named range. */
function periodKey(selection: Pick<WorkHistorySelection, "range" | "dates">): string {
  return selection.dates == null ? selection.range : `${selection.dates.from}..${selection.dates.through}`;
}

export function useContextActivity(api: ApiClient | null, target: ContextTarget, selection: Pick<WorkHistorySelection, "filter" | "range" | "dates" | "workItemId" | "eventId">) {
  const client = useQueryClient();
  const keyOf = (filter: Filter, period: string) => queryKeys.contextActivity(target.connectionId, target.contextId, filter, period, selection.workItemId, selection.eventId);
  const window = selection.dates == null ? null : briefingWindow(selection.dates.from, selection.dates.through);
  const query = useActivityPages(keyOf(selection.filter, periodKey(selection)), () => window?.since ?? rangeSince(selection.range), api !== null,
    (cursor: string | null, since, signal) => dashboardContextActivity(target.contextId, { filter: selection.filter, cursor, limit: 50, work_item_id: selection.workItemId, event_id: selection.eventId, since, until: window?.until ?? null }, { signal }, requireApiClient(api, "Work activity").fetch));
  return { ...query, resetSelection: (next: Pick<WorkHistorySelection, "filter" | "range" | "dates">) => client.removeQueries({ queryKey: keyOf(next.filter, periodKey(next)) }) };
}

/** Every recorded work fact of one job, read page by page until the record is whole. */
export function useJobActivity(api: ApiClient | null, target: ContextTarget) {
  const query = useContextActivity(api, { ...target, runId: null }, { filter: "all", range: "all", dates: null, workItemId: null, eventId: null });
  const { hasNextPage, isFetchingNextPage, isError, fetchNextPage } = query;
  useEffect(() => { if (hasNextPage && !isFetchingNextPage && !isError) void fetchNextPage(); }, [hasNextPage, isFetchingNextPage, isError, fetchNextPage]);
  const items = useMemo(() => query.data?.pages.flatMap(page => page.items), [query.data]);
  return { items, complete: query.isSuccess && !hasNextPage, isPending: query.isPending, isError: query.isError, refetch: query.refetch };
}

export function useGlobalActivity(api: ApiClient | null, connectionId: string | null, selection: Pick<WorkHistorySelection, "filter" | "range" | "dates">, workspaceId?: string) {
  const client = useQueryClient();
  const limit = 50;
  const keyOf = (filter: Filter, period: string) => queryKeys.globalActivity(connectionId, filter, period, limit, workspaceId);
  const window = selection.dates == null ? null : briefingWindow(selection.dates.from, selection.dates.through);
  type Cursor = NonNullable<Awaited<ReturnType<typeof dashboardActivityQuery>>["next_cursor"]>;
  const query = useActivityPages(keyOf(selection.filter, periodKey(selection)), () => window?.since ?? rangeSince(selection.range), api !== null && connectionId !== null,
    (cursor: Cursor | null, since, signal) => dashboardActivityQuery({ filter: selection.filter, limit, cursor, since, until: window?.until ?? null, workspace_id: workspaceId }, { signal }, requireApiClient(api, "Global activity").fetch));
  return { ...query, resetSelection: (next: Pick<WorkHistorySelection, "filter" | "range" | "dates">) => client.removeQueries({ queryKey: keyOf(next.filter, periodKey(next)) }) };
}


export type BriefingWindow = { since: number; until: number };

/** Inclusive display-zone midnight through the next civil day's midnight, exclusive. */
export function briefingWindow(from: string, through = from): BriefingWindow {
  return { since: zonedMidnight(from), until: zonedMidnight(shiftCivilDate(through, 1)) };
}
