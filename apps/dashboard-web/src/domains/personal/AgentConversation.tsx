import { Activity, useEffect, useRef, useState } from "react";
import type { ConversationRequest } from "@/app/workspaceShellStore";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useContextChannelsQuery } from "@/domains/channels/channelQueries";
import type { WorkspaceUrlSnapshot } from "@/app/workspaceUrlState";
import { WorkConversationRoute } from "./WorkConversationRoute";

export function AgentConversation({ target, onNavigate, onOpenDashboard, request = null }: {
  request?: ConversationRequest | null;
  onOpenDashboard?: (snapshot: WorkspaceUrlSnapshot) => void;
  target: ContextTarget;
  onNavigate: (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;
}) {
  const { api } = useConnectionApi(target.connectionId);
  const channels = useContextChannelsQuery(api, target.connectionId, target.contextId);
  const defaultChannel = channels.data?.find((channel) => channel.is_default)?.channel_id ?? null;
  const [selectedChannel, setSelectedChannel] = useState<string | null>(null);
  const [visitedChannels, setVisitedChannels] = useState<readonly string[]>([]);
  const [focusByChannel, setFocusByChannel] = useState<Readonly<Record<string, ContextFocus | null>>>({});
  const activeChannel = selectedChannel ?? defaultChannel;
  const [openingByChannel, setOpeningByChannel] = useState<Readonly<Record<string, number>>>({});
  const openingSequence = useRef(0);
  function recordOpening(channelId: string) {
    const sequence = ++openingSequence.current;
    setOpeningByChannel((openings) => ({ ...openings, [channelId]: sequence }));
  }
  const navigate = (destination: ContextTarget, page?: ContextPage, nextFocus?: ContextFocus | null) => {
    if (destination.connectionId !== target.connectionId || destination.contextId !== target.contextId || page !== "conversation") { onNavigate(destination, page, nextFocus); return; }
    const channelId = nextFocus?.kind === "channel" || nextFocus?.kind === "message" || nextFocus?.kind === "thread" ? nextFocus.channelId : defaultChannel;
    if (channelId === null) return;
    if (channelId !== activeChannel) recordOpening(channelId);
    setSelectedChannel(channelId);
    setVisitedChannels((items) => items.includes(channelId) ? items : [...items, channelId]);
    setFocusByChannel((items) => ({ ...items, [channelId]: nextFocus ?? { kind: "channel", channelId } }));
  };
  const consumedRequest = useRef<ConversationRequest | null>(null);
  useEffect(() => {
    if (request === null || consumedRequest.current === request) return;
    const requestedFocus = request.focus;
    const channelId = requestedFocus?.kind === "channel" || requestedFocus?.kind === "message" || requestedFocus?.kind === "thread" ? requestedFocus.channelId : defaultChannel;
    if (channelId === null) return;
    consumedRequest.current = request;
    recordOpening(channelId);
    setSelectedChannel(channelId);
    setVisitedChannels((items) => items.includes(channelId) ? items : [...items, channelId]);
    setFocusByChannel((items) => ({ ...items, [channelId]: requestedFocus ?? { kind: "channel", channelId } }));
  }, [request, defaultChannel]);
  const channelIds = [...new Set([...(defaultChannel === null ? [] : [defaultChannel]), ...visitedChannels])];
  if (channelIds.length === 0) return <WorkConversationRoute target={target} focus={null} onNavigate={navigate} onOpenDashboard={onOpenDashboard} />;
  return <>{channelIds.map((channelId) => <Activity key={channelId} mode={activeChannel === channelId ? "visible" : "hidden"}><WorkConversationRoute target={target} opening={openingByChannel[channelId]} focus={focusByChannel[channelId] ?? { kind: "channel", channelId }} onNavigate={navigate} onOpenDashboard={onOpenDashboard} takeStarterPrompt={channelId === defaultChannel ? request?.takeStarterPrompt : undefined} /></Activity>)}</>;
}
