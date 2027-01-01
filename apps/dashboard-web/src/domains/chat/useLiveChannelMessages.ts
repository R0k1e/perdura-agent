import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ChannelMessageViewOutput } from "@/generated/ui/schemas";
import { getLocale } from "@/infra/i18n/locale";
import {
  liveChannelMessagesNotServed,
  overlayChannelMessages,
  receiveLiveChannelMessage,
  type IndexedChannelMessages,
} from "@/infra/channelMessagePagination";
import { getPreferredTimeZone } from "@/primitives/timeFormat";
import {
  toChannelChatEvent,
  type ChannelChatEventViewModel,
  type ChannelEventOptions,
} from "./channelChatViewModel";

const NO_LIVE_MESSAGES: readonly ChannelMessageViewOutput[] = [];

type LiveFrames = Readonly<{
  owner: string;
  messages: readonly ChannelMessageViewOutput[];
}>;

/**
 * One conversation as it is drawn: what the query served, with every live frame
 * received since laid over it.
 *
 * `owner` names the conversation (connection, Job, and Task or Channel); frames
 * received for another owner are never drawn here, and switching owner drops
 * them. Each frame costs a lookup against the served conversation's own index,
 * never a re-index of it, and a newer read of the conversation absorbs every
 * frame whose canonical observation it covers, so the live frames are only what the read
 * has not caught up with.
 */
export function useLiveChannelMessages(
  served: IndexedChannelMessages,
  owner: string | null,
): {
  messages: readonly ChannelMessageViewOutput[];
  receive: (frameOwner: string, message: ChannelMessageViewOutput) => void;
} {
  const [live, setLive] = useState<LiveFrames | null>(null);
  const previousOwner = useRef(owner);
  useEffect(() => {
    if (previousOwner.current === owner) return;
    previousOwner.current = owner;
    setLive(null);
  }, [owner]);
  useEffect(() => {
    setLive((current) => {
      if (current === null) {
        return current;
      }
      const remaining = liveChannelMessagesNotServed(current.messages, served);
      return remaining === current.messages
        ? current
        : { owner: current.owner, messages: remaining };
    });
  }, [served]);
  const liveForOwner =
    live !== null && owner !== null && live.owner === owner
      ? live.messages
      : NO_LIVE_MESSAGES;
  const messages = useMemo(
    () => overlayChannelMessages(served, liveForOwner),
    [served, liveForOwner],
  );
  const receive = useCallback(
    (frameOwner: string, message: ChannelMessageViewOutput) => {
      setLive((current) => ({
        owner: frameOwner,
        messages: receiveLiveChannelMessage(
          current !== null && current.owner === frameOwner
            ? current.messages
            : NO_LIVE_MESSAGES,
          message,
        ),
      }));
    },
    [],
  );
  return { messages, receive };
}

/**
 * The chat rows for a conversation, each built once per served Message.
 *
 * A live frame or a keystroke re-renders the host; neither changes a Message
 * already drawn, so its row is reused rather than rebuilt. Everything a row's
 * text depends on beyond the Message itself renews every row when it changes:
 * where its links resolve, the Work Items it names, and the locale and zone its
 * time is written in, which are read here because a row reads them too.
 */
export function useChannelChatEvents(
  messages: readonly ChannelMessageViewOutput[],
  options: ChannelEventOptions | null,
): ChannelChatEventViewModel[] {
  const locale = getLocale();
  const timeZone = getPreferredTimeZone();
  const apiRootUrl = options?.apiRootUrl ?? null;
  const target = options?.target ?? null;
  const workItemIdsByCodeRunId = options?.workItemIdsByCodeRunId;
  const personalContextId = options?.personalContextId;
  const personalTitle = options?.personalTitle;
  const toEvent = useMemo(() => {
    if (apiRootUrl === null || target === null) {
      return null;
    }
    const built = new WeakMap<ChannelMessageViewOutput, ChannelChatEventViewModel>();
    return (message: ChannelMessageViewOutput): ChannelChatEventViewModel => {
      const known = built.get(message);
      if (known !== undefined) {
        return known;
      }
      const event = toChannelChatEvent(message, {
        apiRootUrl,
        target,
        workItemIdsByCodeRunId,
        personalContextId,
        personalTitle,
      });
      built.set(message, event);
      return event;
    };
  }, [apiRootUrl, locale, target, timeZone, workItemIdsByCodeRunId, personalContextId, personalTitle]);
  return useMemo(
    () => (toEvent === null ? [] : messages.map(toEvent)),
    [messages, toEvent],
  );
}
