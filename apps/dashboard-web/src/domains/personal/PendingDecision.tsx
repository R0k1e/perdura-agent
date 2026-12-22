import { useEffect } from "react";
import { SectionEmptyNote } from "@/primitives/SectionEmptyNote";
import { t } from "@/infra/i18n/t";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useChannelMessagesQuery } from "@/domains/channels/channelQueries";
import { useChannelChatEvents } from "@/domains/chat/useLiveChannelMessages";
import { flattenChannelMessagePages } from "@/infra/channelMessagePagination";
import { InteractionCard } from "@/domains/chat/InteractionCards";
import { buildThreadRowIndex } from "@/domains/chat/ChannelThread";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { FailureNote } from "@/infra/platform/failurePresentation";

export function PendingDecision({ connectionId, contextId, channelId, messageId }: { connectionId: string; contextId: string; channelId: string; messageId: string }) {
  const { api } = useConnectionApi(connectionId);
  const query = useChannelMessagesQuery(api, connectionId, contextId, channelId);
  const events = useChannelChatEvents(flattenChannelMessagePages(query.data?.pages).messages, api === null ? null : { apiRootUrl: api.rootUrl(), target: { connectionId, contextId, inferenceId: null } });
  // A request that joined an earlier unanswered one of its Run is decided on that card.
  const { approvalChecklists } = buildThreadRowIndex(events);
  const headId = approvalChecklists.joined.has(messageId)
    ? [...approvalChecklists.members].find(([, members]) => members.some(member => member.messageId === messageId))?.[0] ?? messageId
    : messageId;
  const event = events.find(item => item.messageId === headId);
  useEffect(() => {
    if (event === undefined && query.hasNextPage && !query.isFetchingNextPage) void query.fetchNextPage();
  }, [event, query.hasNextPage, query.isFetchingNextPage, query.fetchNextPage]);
  if (event === undefined && query.isError) return <FailureNote failure={query.error} />;
  if (event === undefined && (query.isPending || query.isFetchingNextPage)) return <LoadingIndicator label={t("personal.loadingRequest")} />;
  if (event === undefined || api === null) return <SectionEmptyNote statement={t("personal.unavailable")} />;
  return <div className="personal-inline-decision"><InteractionCard key={JSON.stringify([connectionId, contextId, channelId, headId])} inline event={event} checklist={approvalChecklists.members.get(headId) ?? []} context={{ contextId, api }} footer={null} /></div>;
}
