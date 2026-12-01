// @vitest-environment jsdom

import { act, createElement, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAcknowledgeChannelRead } from "./useAcknowledgeChannelRead";
import type { ApiClient } from "@/infra/platform/apiClient";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const markChannelSeenMock = vi.hoisted(() => vi.fn());
const invalidateQueriesMock = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));

vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries: invalidateQueriesMock }),
}));

vi.mock("@/generated/ui/client", () => ({
  dashboardChannelsSeen: markChannelSeenMock,
}));

vi.mock("@/infra/platform/mutationIntent", () => ({
  createMutationIntent: (value: unknown) => value,
  mutationRequestOptions: () => ({}),
}));

vi.mock("@/infra/query/keys", () => ({
  queryKeys: {
    contextAttention: (connectionId: string) => ["contexts", connectionId, "attention"],
    contextDirectory: (connectionId: string) => ["contexts", connectionId, "directory"],
    workspaceReceipts: (connectionId: string, contextId: string) => ["contexts", connectionId, "context", contextId, "receipts"],
    contextChannels: (connectionId: string, contextId: string) => [
      "job-channels",
      connectionId,
      contextId,
    ],
  },
}));

type Deferred = {
  readonly promise: Promise<void>;
  readonly resolve: () => void;
};

function deferred(): Deferred {
  let resolvePromise: (() => void) | null = null;
  const promise = new Promise<void>((resolve) => {
    resolvePromise = resolve;
  });
  return {
    promise,
    resolve: () => resolvePromise?.(),
  };
}

async function settleMicrotasks(): Promise<void> {
  for (let index = 0; index < 8; index += 1) {
    await Promise.resolve();
  }
}

type Acknowledge = (messageId: string) => Promise<void>;

function AcknowledgeHarness({ onReady }: { onReady: (value: Acknowledge) => void }) {
  const acknowledge = useAcknowledgeChannelRead({
    api: {
      rootUrl: () => "http://localhost",
      url: (path: string) => path,
      fetch: vi.fn(),
    } satisfies ApiClient,
    connectionId: "connection-1",
    contextId: "job-1",
    channelId: "channel-1",
  });

  useEffect(() => {
    onReady(acknowledge);
  }, [acknowledge, onReady]);
  return null;
}

describe("useAcknowledgeChannelRead", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
    markChannelSeenMock.mockReset();
    invalidateQueriesMock.mockClear();
  });

  it("serializes channel acknowledgements and suppresses exact duplicates", async () => {
    const calls: string[] = [];
    const completions: Deferred[] = [];
    let active = 0;
    let maximumActive = 0;
    markChannelSeenMock.mockImplementation(
      async (
        _contextId: string,
        _channelId: string,
        payload: { through_message_id: string },
      ) => {
        calls.push(payload.through_message_id);
        active += 1;
        maximumActive = Math.max(maximumActive, active);
        const completion = deferred();
        completions.push(completion);
        await completion.promise;
        active -= 1;
      },
    );

    const acknowledgeOneRef: { current: Acknowledge | null } = { current: null };
    const acknowledgeTwoRef: { current: Acknowledge | null } = { current: null };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onReadyOne = (value: Acknowledge): void => {
      acknowledgeOneRef.current = value;
    };
    const onReadyTwo = (value: Acknowledge): void => {
      acknowledgeTwoRef.current = value;
    };
    await act(async () => {
      root.render(
        createElement(
          "div",
          null,
          createElement(AcknowledgeHarness, { key: "one", onReady: onReadyOne }),
          createElement(AcknowledgeHarness, { key: "two", onReady: onReadyTwo }),
        ),
      );
      await settleMicrotasks();
    });
    const acknowledgeOne = acknowledgeOneRef.current;
    const acknowledgeTwo = acknowledgeTwoRef.current;
    if (acknowledgeOne === null || acknowledgeTwo === null) {
      throw new Error("AcknowledgeHarnesses did not expose acknowledgement callbacks");
    }

    const first = acknowledgeOne("message-1");
    await settleMicrotasks();
    const duplicate = acknowledgeTwo("message-1");
    const second = acknowledgeTwo("message-2");
    await settleMicrotasks();

    expect(calls).toEqual(["message-1"]);
    expect(maximumActive).toBe(1);

    completions[0]?.resolve();
    await settleMicrotasks();
    expect(calls).toEqual(["message-1", "message-2"]);
    expect(maximumActive).toBe(1);

    completions[1]?.resolve();
    await Promise.all([first, duplicate, second]);

    const afterCleanup = acknowledgeOne("message-3");
    await settleMicrotasks();
    expect(calls).toEqual(["message-1", "message-2", "message-3"]);
    completions[2]?.resolve();
    await afterCleanup;
    await acknowledgeOne("message-3");
    expect(calls).toEqual(["message-1", "message-2", "message-3"]);
    await act(async () => {
      root.unmount();
    });
  });
});
