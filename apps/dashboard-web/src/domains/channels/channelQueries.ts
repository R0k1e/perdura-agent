import { useInfiniteQuery, useQuery, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import type { ApiClient } from "@/infra/platform/apiClient";
import { requireApiClient } from "@/infra/platform/apiClient";
import { dashboardChannelsList, dashboardChannelsMessages, dashboardChannelsReplyThread } from "@/generated/ui/client";
import type { DashboardChannelMessagePageOutput } from "@/generated/ui/schemas";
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

export function useChannelMessagesQuery(api: ApiClient | null, connectionId: string, contextId: string, channelId: string | null, options?: { includeActivity?: boolean; enabled?: boolean }) {
  const client = useQueryClient();
  const includeActivity = options?.includeActivity === true;
  const baseHeadKey = queryKeys.channelMessages(connectionId, contextId, channelId ?? "none");
  const headKey = includeActivity ? ([...baseHeadKey, "activity"] as const) : baseHeadKey;
  const baseHistoryKey = queryKeys.channelMessageHistory(connectionId, contextId, channelId ?? "none");
  const historyKey = includeActivity ? ([...baseHistoryKey, "activity"] as const) : baseHistoryKey;
  const baseArchiveKey = queryKeys.channelMessageArchive(connectionId, contextId, channelId ?? "none");
  const archiveKey = includeActivity ? ([...baseArchiveKey, "activity"] as const) : baseArchiveKey;
  const archive = useQuery<DashboardChannelMessagePageOutput[]>({ queryKey: archiveKey, queryFn: () => [], initialData: [], enabled: false });
  const enabled = api !== null && channelId !== null && (options?.enabled ?? true);
  const head = useQuery({
    queryKey: headKey,
    queryFn: async ({ signal }) => {
      if (channelId === null) throw new Error("A channel is required to read messages");
      const previous = client.getQueryData<DashboardChannelMessagePageOutput>(headKey);
      const read = (cursor: string | null) => dashboardChannelsMessages(contextId, channelId, { cursor, limit: 50, ...(includeActivity ? { include_activity: true } : {}) }, { signal }, requireApiClient(api, "channel messages").fetch);
      const newest = await read(null);
      if (includeActivity) {
        return newest;
      }
      const pages = [newest];
      const boundary = previous?.messages[0]?.message_id;
      let page = newest;
      // Reconnect may have missed more than one head page. Stop at known history.
      while (previous !== undefined && page.has_more && page.next_cursor != null && !page.messages.some((message) => message.message_id === boundary)) {
        page = await read(page.next_cursor);
        pages.push(page);
      }
      const messages = pages.flatMap((entry) => entry.messages);
      if (previous !== undefined) {
        const history = client.getQueryData<InfiniteData<DashboardChannelMessagePageOutput, string | null>>(historyKey);
        client.setQueryData<DashboardChannelMessagePageOutput[]>(archiveKey, (archivedPages = []) => {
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
      return pageParam === null ? head.data : dashboardChannelsMessages(contextId, channelId, { cursor: pageParam, limit: 50, ...(includeActivity ? { include_activity: true } : {}) }, { signal }, requireApiClient(api, "channel messages").fetch);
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
