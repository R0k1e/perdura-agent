import type {
  ChannelMessageViewOutput,
  DashboardChannelActivityItemOutput,
  DashboardChannelActivityPageOutput,
  ChannelMessagePageOutput,
} from "@/generated/ui/schemas";

/**
 * One served conversation, indexed by MessageId once so that overlaying live
 * frames on it never re-derives the index from the whole conversation.
 */
export type IndexedChannelMessages = Readonly<{
  messages: readonly ChannelMessageViewOutput[];
  indexById: ReadonlyMap<string, number>;
}>;

/**
 * Index served sequences by MessageId without re-deriving an order.
 *
 * The runtime commits Messages in one order and serves them in it; `created_at`
 * is stamped where each Message was produced, so it cannot order Messages from
 * two producers against each other. A Message already present is replaced where
 * it stands, and one that is not is appended.
 */
export function indexChannelMessages(
  sequences: Iterable<readonly ChannelMessageViewOutput[]>,
): IndexedChannelMessages {
  const messages: ChannelMessageViewOutput[] = [];
  const indexById = new Map<string, number>();
  for (const sequence of sequences) {
    for (const message of sequence) {
      const known = indexById.get(message.message_id);
      if (known === undefined) {
        indexById.set(message.message_id, messages.length);
        messages.push(message);
        continue;
      }
      if (message.observation_position >= messages[known].observation_position) messages[known] = message;
    }
  }
  return { messages, indexById };
}

/**
 * The served conversation with the live frames received since it was read laid
 * over it: only a newer observation replaces a known Message; an unseen one follows. Only the frames
 * are looked up; the conversation's own index is reused as it is.
 */
export function overlayChannelMessages(
  served: IndexedChannelMessages,
  live: readonly ChannelMessageViewOutput[],
): readonly ChannelMessageViewOutput[] {
  if (live.length === 0) {
    return served.messages;
  }
  const merged = [...served.messages];
  for (const message of live) {
    const known = served.indexById.get(message.message_id);
    if (known === undefined) {
      merged.push(message);
      continue;
    }
    if (message.observation_position > served.messages[known].observation_position) merged[known] = message;
  }
  return merged;
}

/** One live frame received: it replaces the frame for its Message, or follows. */
export function receiveLiveChannelMessage(
  live: readonly ChannelMessageViewOutput[],
  message: ChannelMessageViewOutput,
): ChannelMessageViewOutput[] {
  const known = live.findIndex((entry) => entry.message_id === message.message_id);
  if (known === -1) {
    return [...live, message];
  }
  const next = [...live];
  if (message.observation_position >= next[known].observation_position) next[known] = message;
  return next;
}

/** Keep only frames newer than the canonical observation of that Message. */
export function liveChannelMessagesNotServed(
  live: readonly ChannelMessageViewOutput[],
  served: IndexedChannelMessages,
): readonly ChannelMessageViewOutput[] {
  const remaining = live.filter((message) => {
    const known = served.indexById.get(message.message_id);
    return known === undefined || (message.observation_position > served.messages[known].observation_position);
  });
  return remaining.length === live.length ? live : remaining;
}

/**
 * One conversation from the query's pages.
 *
 * The runtime serves newest-first on both axes: page 0 holds the newest
 * Messages, page N+1 holds older ones than N, and each page holds its own
 * newest-first (`messages_for_channel` pages backwards from a
 * `before_message_id` cursor). A conversation reads oldest-first, so both axes
 * are reversed — the pages and the Messages inside each one.
 *
 * This is a reversal of the served sequence, not a sort. `created_at` is
 * stamped where each Message was produced and cannot order two producers
 * against each other, so it is never consulted.
 */
export function flattenChannelMessagePages(
  pages: readonly ChannelMessagePageOutput[] | undefined,
): IndexedChannelMessages {
  return indexChannelMessages(
    [...(pages ?? [])].reverse().map((page) => [...page.messages].reverse()),
  );
}

/** Stable identity of one item in a channel activity page. */
export function activityItemKey(item: DashboardChannelActivityItemOutput): string | null {
  if (item.kind === "message" && item.message != null) {
    return `message:${item.message.message_id}`;
  }
  if (item.kind === "code_run" && item.code_run != null) {
    return `code_run:${item.code_run.code_run_id}`;
  }
  return null;
}

export type FlattenedChannelActivity = Readonly<{
  servedMessages: IndexedChannelMessages;
  codeRunItems: readonly DashboardChannelActivityItemOutput[];
  orderKeyByMessageId: ReadonlyMap<string, number>;
}>;

/**
 * Flatten newest-first channel activity pages into one oldest-first view of
 * messages and CodeRuns.
 *
 * Pages arrive newest-first (`[head, ...archive, ...history]`) and each page's
 * items are newest-first. Walking oldest-to-newest deduplicates both messages
 * (newest `observation_position` wins in place) and CodeRuns (newest page
 * observation wins in place, so a running CodeRun updates to settled without
 * doubling and displaced head items never gap or duplicate against older pages).
 */
export function flattenChannelActivityPages(
  pages: readonly DashboardChannelActivityPageOutput[] | undefined,
): FlattenedChannelActivity {
  const messageSequences: ChannelMessageViewOutput[][] = [];
  const codeRunItems: DashboardChannelActivityItemOutput[] = [];
  const codeRunIndexById = new Map<string, number>();
  const orderKeyByMessageId = new Map<string, number>();
  for (const page of [...(pages ?? [])].reverse()) {
    const pageMessages: ChannelMessageViewOutput[] = [];
    for (const item of [...page.items].reverse()) {
      if (item.kind === "message" && item.message != null) {
        pageMessages.push(item.message);
        orderKeyByMessageId.set(item.message.message_id, item.order_key);
      } else if (item.kind === "code_run" && item.code_run != null) {
        const known = codeRunIndexById.get(item.code_run.code_run_id);
        if (known === undefined) {
          codeRunIndexById.set(item.code_run.code_run_id, codeRunItems.length);
          codeRunItems.push(item);
        } else {
          codeRunItems[known] = item;
        }
      }
    }
    if (pageMessages.length > 0) {
      messageSequences.push(pageMessages);
    }
  }
  return {
    servedMessages: indexChannelMessages(messageSequences),
    codeRunItems,
    orderKeyByMessageId,
  };
}
