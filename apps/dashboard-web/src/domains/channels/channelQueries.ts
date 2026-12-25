import { useInfiniteQuery, useQuery, useQueryClient, type InfiniteData } from "@tanstack/react-query";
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

export function useChannelMessagesQuery(api: ApiClient | null, connectionId: string, contextId: string, channelId: string | null, options?: { enabled?: boolean }) {
  const client = useQueryClient();
  const headKey = queryKeys.channelMessages(connectionId, contextId, channelId ?? "none");
  const historyKey = queryKeys.channelMessageHistory(connectionId, contextId, channelId ?? "none");
  const archiveKey = queryKeys.channelMessageArchive(connectionId, contextId, channelId ?? "none");
  const archive = useQuery<ChannelMessagePageOutput[]>({ queryKey: archiveKey, queryFn: () => [], initialData: [], enabled: false });
  const enabled = api !== null && channelId !== null && (options?.enabled ?? true);
  const head = useQuery({
    queryKey: headKey,
    queryFn: async ({ signal }) => {
      if (channelId === null) throw new Error("A channel is required to read messages");
      const previous = client.getQueryData<ChannelMessagePageOutput>(headKey);
      const read = (cursor: string | null) => dashboardChannelsMessages(contextId, channelId, { cursor, limit: 50 }, { signal }, requireApiClient(api, "channel messages").fetch);
      const newest = await read(null);
      const pages = [newest];
      const boundary = previous?.messages[0]?.message_id;
      let page = newest;
      // Reconnect may have missed more than one head page. Stop at known history.
      while (previous !== undefined && boundary !== undefined && page.has_more && page.next_cursor != null && !page.messages.some((message) => message.message_id === boundary)) {
        page = await read(page.next_cursor);
        pages.push(page);
      }
      const messages = pages.flatMap((entry) => entry.messages);
      if (previous !== undefined) {
        const history = client.getQueryData<InfiniteData<ChannelMessagePageOutput, string | null>>(historyKey);
        client.setQueryData<ChannelMessagePageOutput[]>(archiveKey, (archivedPages = []) => {
          const known = new Set([...messages, ...(history?.pages[0]?.messages ?? [])].map((message) => message.message_id));
          const archived = previous.messages.filter((message) => !known.has(message.message_id));
          return archived.length === 0 ? archivedPages : [{ ...previous, messages: archived }, ...archivedPages];
        });
      }
      return { ...newest, messages };
    },
    enabled,
  });
  const history = useInfiniteQuery({
    queryKey: historyKey,
    initialPageParam: null as string | null,
    staleTime: Infinity,
    refetchOnMount: false,
    queryFn: ({ pageParam, signal }) => {
      if (channelId === null || head.data === undefined) throw new Error("A channel head is required to read history");
      return pageParam === null ? head.data : dashboardChannelsMessages(contextId, channelId, { cursor: pageParam, limit: 50 }, { signal }, requireApiClient(api, "channel messages").fetch);
    },
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    enabled: enabled && head.data !== undefined,
  });
  return {
    ...history,
    data: head.data === undefined ? undefined : { pages: [head.data, ...archive.data, ...(history.data?.pages ?? [])], pageParams: [null, ...archive.data.map(() => null), ...(history.data?.pageParams ?? [])] },
    isPending: head.isPending,
    isSuccess: head.isSuccess && history.isSuccess,
    isError: head.isError || history.isError,
    error: head.error ?? history.error,
    refetch: head.refetch,
  };
}

async function readActivitySlice(
  read: (cursor: string | null) => Promise<DashboardChannelActivityPageOutput>,
  startCursor: string | null,
): Promise<DashboardChannelActivityPageOutput> {
  let cursor = startCursor;
  let page = await read(cursor);
  // A bounded server scan may return an empty page with has_more=true when no
  // channel CodeRuns fell inside that scan window; keep advancing until items
  // arrive or history ends.
  while (
    page.items.length === 0 &&
    page.has_more &&
    page.next_cursor != null &&
    page.next_cursor !== cursor
  ) {
    cursor = page.next_cursor;
    page = await read(cursor);
  }
  return page;
}

export function useChannelActivityQuery(
  api: ApiClient | null,
  connectionId: string,
  contextId: string,
  channelId: string | null,
  options?: { enabled?: boolean },
) {
  const client = useQueryClient();
  const headKey = queryKeys.channelActivity(connectionId, contextId, channelId ?? "none");
  const historyKey = queryKeys.channelActivityHistory(connectionId, contextId, channelId ?? "none");
  const archiveKey = queryKeys.channelActivityArchive(connectionId, contextId, channelId ?? "none");
  const archive = useQuery<DashboardChannelActivityPageOutput[]>({
    queryKey: archiveKey,
    queryFn: () => [],
    initialData: [],
    enabled: false,
  });
  const enabled = api !== null && channelId !== null && (options?.enabled ?? true);
  const head = useQuery({
    queryKey: headKey,
    queryFn: async ({ signal }) => {
      if (channelId === null) throw new Error("A channel is required to read activity");
      const previous = client.getQueryData<DashboardChannelActivityPageOutput>(headKey);
      const read = (cursor: string | null) =>
        dashboardChannelsActivity(
          contextId,
          channelId,
          { cursor, limit: 50 },
          { signal },
          requireApiClient(api, "channel activity").fetch,
        );
      const newest = await readActivitySlice(read, null);
      const pages = [newest];
      const boundary = previous?.items[0] === undefined ? null : activityItemKey(previous.items[0]);
      let page = newest;
      let lastCursor: string | null = null;
      // Catch up across pages when new messages or CodeRuns displace the previous head,
      // stopping as soon as the previous head boundary is reached.
      while (
        previous !== undefined &&
        boundary !== null &&
        page.has_more &&
        page.next_cursor != null &&
        page.next_cursor !== lastCursor &&
        !page.items.some((item) => activityItemKey(item) === boundary)
      ) {
        lastCursor = page.next_cursor;
        page = await read(lastCursor);
        pages.push(page);
      }
      const items = pages.flatMap((entry) => entry.items);
      if (previous !== undefined) {
        const history = client.getQueryData<InfiniteData<DashboardChannelActivityPageOutput, string | null>>(historyKey);
        client.setQueryData<DashboardChannelActivityPageOutput[]>(archiveKey, (archivedPages = []) => {
          const known = new Set(
            [...items, ...(history?.pages[0]?.items ?? [])]
              .map(activityItemKey)
              .filter((key): key is string => key !== null),
          );
          const archived = previous.items.filter((item) => {
            const key = activityItemKey(item);
            return key !== null && !known.has(key);
          });
          return archived.length === 0 ? archivedPages : [{ ...previous, items: archived }, ...archivedPages];
        });
      }
      return { ...newest, items };
    },
    enabled,
  });
  const history = useInfiniteQuery({
    queryKey: historyKey,
    initialPageParam: null as string | null,
    staleTime: Infinity,
    refetchOnMount: false,
    queryFn: ({ pageParam, signal }) => {
      if (channelId === null || head.data === undefined) {
        throw new Error("A channel activity head is required to read history");
      }
      if (pageParam === null) {
        return head.data;
      }
      const read = (cursor: string | null) =>
        dashboardChannelsActivity(
          contextId,
          channelId,
          { cursor, limit: 50 },
          { signal },
          requireApiClient(api, "channel activity").fetch,
        );
      return readActivitySlice(read, pageParam);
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
