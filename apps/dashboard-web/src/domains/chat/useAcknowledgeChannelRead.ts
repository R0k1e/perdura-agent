import { useCallback, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { dashboardChannelsSeen } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";

type ChannelReadAcknowledgement = {
  readonly promise: Promise<void>;
};

type ChannelReadAcknowledgementQueue = {
  readonly entries: Map<string, ChannelReadAcknowledgement>;
  tail: Promise<void>;
};

const channelReadAcknowledgementQueues = new Map<
  string,
  ChannelReadAcknowledgementQueue
>();

function channelReadAcknowledgementQueueKey(
  connectionId: string,
  contextId: string,
  channelId: string,
): string {
  return JSON.stringify([connectionId, contextId, channelId]);
}

function enqueueChannelReadAcknowledgement(
  key: string,
  messageId: string,
  run: () => Promise<void>,
): Promise<void> {
  const queue = channelReadAcknowledgementQueues.get(key) ?? {
    entries: new Map<string, ChannelReadAcknowledgement>(),
    tail: Promise.resolve(),
  };
  channelReadAcknowledgementQueues.set(key, queue);
  const existing = queue.entries.get(messageId);
  if (existing !== undefined) {
    return existing.promise;
  }
  const promise = queue.tail.then(run, run);
  queue.entries.set(messageId, { promise });
  queue.tail = promise.then(
    () => undefined,
    () => undefined,
  );
  void promise.then(
    () => {
      queue.entries.delete(messageId);
      if (queue.entries.size === 0) {
        channelReadAcknowledgementQueues.delete(key);
      }
    },
    () => {
      queue.entries.delete(messageId);
      if (queue.entries.size === 0) {
        channelReadAcknowledgementQueues.delete(key);
      }
    },
  );
  return promise;
}

// Advancing the reader's position in one channel, for whichever surface displayed
// it. The position is stored and derived per channel, so it is written by naming
// the channel and its canonical Context owner. The surface calls it with the
// message the reader has just seen.
export function useAcknowledgeChannelRead({
  api,
  connectionId,
  contextId,
  channelId,
}: {
  api: ApiClient | null;
  connectionId: string | null;
  contextId: string | null;
  channelId: string | null;
}): (messageId: string) => Promise<void> {
  const queryClient = useQueryClient();
  const acknowledgedPositionRef = useRef<string>("");

  return useCallback(
    async (messageId: string): Promise<void> => {
      if (
        api === null ||
        connectionId === null ||
        contextId === null ||
        channelId === null ||
        messageId === ""
      ) {
        return;
      }
      const position = JSON.stringify([
        connectionId,
        contextId,
        channelId,
        messageId,
      ]);
      if (acknowledgedPositionRef.current === position) {
        return;
      }
      acknowledgedPositionRef.current = position;
      const key = channelReadAcknowledgementQueueKey(
        connectionId,
        contextId,
        channelId,
      );
      return enqueueChannelReadAcknowledgement(key, messageId, async () => {
        await dashboardChannelsSeen(
          contextId,
          channelId,
          { through_message_id: messageId },
          mutationRequestOptions(
            createMutationIntent({ contextId, channelId, throughMessageId: messageId }),
          ),
          api.fetch,
        );
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: queryKeys.contextAttention(connectionId) }),
          queryClient.invalidateQueries({ queryKey: queryKeys.contextChannels(connectionId, contextId) }),
          queryClient.invalidateQueries({ queryKey: queryKeys.contextDirectory(connectionId) }),
          queryClient.invalidateQueries({ queryKey: queryKeys.workspaceReceipts(connectionId, contextId) }),
        ]);
      });
    },
    [api, channelId, connectionId, contextId, queryClient],
  );
}
