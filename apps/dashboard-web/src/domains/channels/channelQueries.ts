import { useInfiniteQuery, useQuery, useQueryClient, type InfiniteData, type QueryKey } from "@tanstack/react-query";
import type { ApiClient } from "@/infra/platform/apiClient";
import { requireApiClient } from "@/infra/platform/apiClient";
import {
  dashboardChannelsActivity,
  dashboardChannelsList,
  dashboardChannelsMessages,
  dashboardChannelsReplyThread,
} from "@/generated/ui/client";
import type {
  ChannelMessagePageOutput,
  ChannelMessageViewOutput,
  DashboardChannelActivityItemOutput,
  DashboardChannelActivityPageOutput,
} from "@/generated/ui/schemas";
import { activityItemKey } from "@/infra/channelMessagePagination";
import { queryKeys } from "@/infra/query/keys";

export function useContextChannelsQuery(api: ApiClient | null, connectionId: string, contextId: string, options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: queryKeys.contextChannels(connectionId, contextId),
    queryFn: ({ signal }) => dashboardChannelsList(contextId, { signal }, requireApiClient(api, "context channels").fetch),
    enabled: api !== null && (options?.enabled ?? true),
  });
}

/**
 * Whether any of a Context's channels has unread messages. Each channel keeps its own
 * count and none is summed here: the read cursor stays the one authority, so a second
 * counter cannot drift from it.
 */
export function useContextHasUnread(api: ApiClient | null, connectionId: string | undefined, contextId: string | undefined): boolean {
  const channels = useContextChannelsQuery(api, connectionId ?? "", contextId ?? "", { enabled: connectionId !== undefined && contextId !== undefined });
  return connectionId !== undefined && contextId !== undefined && (channels.data?.some((channel) => channel.unread_count > 0) ?? false);
}

type ChannelFeedPage = {
  has_more: boolean;
  next_cursor?: string | null;
};

type ChannelFeedConfig<Page extends ChannelFeedPage, Item> = {
  headKey: QueryKey;
  historyKey: QueryKey;
  archiveKey: QueryKey;
  enabled: boolean;
  advanceEmptyPages?: boolean;
  readPage: (cursor: string | null, signal: AbortSignal) => Promise<Page>;
  itemsOf: (page: Page) => readonly Item[];
  withItems: (page: Page, items: Item[]) => Page;
  keyOf: (item: Item) => string | null;
};

async function readFeedSlice<Page extends ChannelFeedPage, Item>(
  read: (cursor: string | null) => Promise<Page>,
  itemsOf: (page: Page) => readonly Item[],
  startCursor: string | null,
  advanceEmptyPages: boolean,
): Promise<Page> {
  let cursor = startCursor;
  let page = await read(cursor);
  if (!advanceEmptyPages) {
    return page;
  }
  // A bounded server scan may return an empty page with has_more=true when no
  // channel CodeRuns fell inside that scan window; keep advancing until items
  // arrive or history ends.
  while (
    itemsOf(page).length === 0 &&
    page.has_more &&
    page.next_cursor != null &&
    page.next_cursor !== cursor
  ) {
    cursor = page.next_cursor;
    page = await read(cursor);
  }
  return page;
}

/**
 * Shared head + catch-up + displacement-archive + older-page pagination for
 * newest-first channel feeds (messages and interleaved channel activity).
 */
function useChannelFeedQuery<Page extends ChannelFeedPage, Item>({
  headKey,
  historyKey,
  archiveKey,
  enabled,
  advanceEmptyPages = false,
  readPage,
  itemsOf,
  withItems,
  keyOf,
}: ChannelFeedConfig<Page, Item>) {
  const client = useQueryClient();
  const archive = useQuery<Page[]>({
    queryKey: archiveKey,
    queryFn: () => [],
    initialData: [],
    enabled: false,
  });
  const head = useQuery({
    queryKey: headKey,
    queryFn: async ({ signal }) => {
      const previous = client.getQueryData<Page>(headKey);
      const read = (cursor: string | null) => readPage(cursor, signal);
      const newest = await readFeedSlice(read, itemsOf, null, advanceEmptyPages);
      const pages = [newest];
      const firstPrevious = previous === undefined ? undefined : itemsOf(previous)[0];
      const boundary = firstPrevious === undefined ? null : keyOf(firstPrevious);
      let page = newest;
      let lastCursor: string | null = null;
      // Reconnect or concurrent arrivals may have displaced more than one head
      // page. An empty previous head means every arrived item is new, so keep
      // reading until history ends; otherwise stop at the previous head.
      while (
        previous !== undefined &&
        page.has_more &&
        page.next_cursor != null &&
        page.next_cursor !== lastCursor &&
        (boundary === null || !itemsOf(page).some((item) => keyOf(item) === boundary))
      ) {
        lastCursor = page.next_cursor;
        page = await read(lastCursor);
        pages.push(page);
      }
      const items = pages.flatMap((entry) => itemsOf(entry));
      if (previous !== undefined) {
        const history = client.getQueryData<InfiniteData<Page, string | null>>(historyKey);
        client.setQueryData<Page[]>(archiveKey, (archivedPages = []) => {
          const historyFirst = history?.pages[0];
          const known = new Set(
            [...items, ...(historyFirst === undefined ? [] : itemsOf(historyFirst))]
              .map(keyOf)
              .filter((key): key is string => key !== null),
          );
          const archived = itemsOf(previous).filter((item) => {
            const key = keyOf(item);
            return key !== null && !known.has(key);
          });
          return archived.length === 0 ? archivedPages : [withItems(previous, archived), ...archivedPages];
        });
      }
      return withItems(newest, items);
    },
    enabled,
  });
  const history = useInfiniteQuery({
    queryKey: historyKey,
    initialPageParam: null as string | null,
    staleTime: Infinity,
    refetchOnMount: false,
    queryFn: ({ pageParam, signal }) => {
      if (head.data === undefined) {
        throw new Error("A channel head is required to read history");
      }
      if (pageParam === null) {
        return head.data;
      }
      return readFeedSlice(
        (cursor) => readPage(cursor, signal),
        itemsOf,
        pageParam,
        advanceEmptyPages,
      );
    },
    getNextPageParam: (lastPage) => (lastPage.has_more ? (lastPage.next_cursor ?? undefined) : undefined),
    enabled: enabled && head.data !== undefined,
  });
  return {
    ...history,
    data:
      head.data === undefined
        ? undefined
        : {
            pages: [head.data, ...archive.data, ...(history.data?.pages ?? [])],
            pageParams: [null, ...archive.data.map(() => null), ...(history.data?.pageParams ?? [])],
          },
    isPending: head.isPending,
    isSuccess: head.isSuccess && history.isSuccess,
    isError: head.isError || history.isError,
    error: head.error ?? history.error,
    refetch: head.refetch,
  };
}

export function useChannelMessagesQuery(
  api: ApiClient | null,
  connectionId: string,
  contextId: string,
  channelId: string | null,
  options?: { enabled?: boolean },
) {
  return useChannelFeedQuery<ChannelMessagePageOutput, ChannelMessageViewOutput>({
    headKey: queryKeys.channelMessages(connectionId, contextId, channelId ?? "none"),
    historyKey: queryKeys.channelMessageHistory(connectionId, contextId, channelId ?? "none"),
    archiveKey: queryKeys.channelMessageArchive(connectionId, contextId, channelId ?? "none"),
    enabled: api !== null && channelId !== null && (options?.enabled ?? true),
    readPage: (cursor, signal) => {
      if (channelId === null) throw new Error("A channel is required to read messages");
      return dashboardChannelsMessages(
        contextId,
        channelId,
        { cursor, limit: 50 },
        { signal },
        requireApiClient(api, "channel messages").fetch,
      );
    },
    itemsOf: (page) => page.messages,
    withItems: (page, messages) => ({ ...page, messages }),
    keyOf: (message) => message.message_id,
  });
}

export function useChannelActivityQuery(
  api: ApiClient | null,
  connectionId: string,
  contextId: string,
  channelId: string | null,
  options?: { enabled?: boolean },
) {
  return useChannelFeedQuery<DashboardChannelActivityPageOutput, DashboardChannelActivityItemOutput>({
    headKey: queryKeys.channelActivity(connectionId, contextId, channelId ?? "none"),
    historyKey: queryKeys.channelActivityHistory(connectionId, contextId, channelId ?? "none"),
    archiveKey: queryKeys.channelActivityArchive(connectionId, contextId, channelId ?? "none"),
    enabled: api !== null && channelId !== null && (options?.enabled ?? true),
    advanceEmptyPages: true,
    readPage: (cursor, signal) => {
      if (channelId === null) throw new Error("A channel is required to read activity");
      return dashboardChannelsActivity(
        contextId,
        channelId,
        { cursor, limit: 50 },
        { signal },
        requireApiClient(api, "channel activity").fetch,
      );
    },
    itemsOf: (page) => page.items,
    withItems: (page, items) => ({ ...page, items }),
    keyOf: activityItemKey,
  });
}

export function useChannelReplyThreadQuery(api: ApiClient | null, connectionId: string, contextId: string, channelId: string | null, anchor: string | null) {
  return useInfiniteQuery({
    initialPageParam: null as string | null,
    queryKey: queryKeys.channelReplyThread(connectionId, contextId, channelId ?? "none", anchor ?? "none"),
    queryFn: ({ pageParam, signal }) => {
      if (channelId === null || anchor === null) throw new Error("A channel and reply anchor are required");
      return dashboardChannelsReplyThread(contextId, channelId, { anchor, cursor: pageParam, limit: 200 }, { signal }, requireApiClient(api, "channel reply thread").fetch);
    },
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    enabled: api !== null && channelId !== null && anchor !== null,
  });
}
