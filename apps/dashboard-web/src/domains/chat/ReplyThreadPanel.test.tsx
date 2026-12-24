// @vitest-environment jsdom

const interactionContext = { contextId: "job-1", api: { rootUrl: () => "https://backend.example", url: (path: string) => path, fetch: globalThis.fetch } };

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ReplyThreadPanel } from "./ReplyThreadPanel";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({ api: { url: (path: string) => path } }),
}));

function threadEvent(
  messageId: string,
  overrides: Partial<ChannelChatEventViewModel>,
): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: "",
    channel: "channel-1",
    id: `channel:${messageId}`,
    interactionLifecycle: null,
    interactionRequest: null,
    interactionResponse: null,
    kind: "agent",
    messageId,
    messageKind: "message",
    originatingCodeRun: null,
    replyParent: null,
    replyToMessageId: null,
    senderAvatarLabel: "P",
    senderKey: "task:planner",
    senderName: "Planner",
    sentAt: 1,
    sentAtLabel: "09:41",
    tagLabel: null,
    runInboxDeliveries: [],
    workItemIds: [],
    ...overrides,
  };
}

/**
 * A thread that branches: two replies answer the root and one answers a reply.
 * The runtime committed them in this order, and this is the order they are
 * served in.
 */
const ROOT = threadEvent("M1", {
  body: "The deployment finished and the sandbox is idle again.",
});
const BRANCHING_REPLIES = [
  threadEvent("M2", {
    body: "Understood, parked until the morning review.",
    kind: "user",
    replyParent: {
      message_id: "M1",
      preview: "The deployment finished and the sandbox is idle again.",
      sender_display_name: "Planner",
    },
    replyToMessageId: "M1",
    senderName: "Operator",
    sentAtLabel: "09:43",
  }),
  threadEvent("M3", {
    body: "I put the review window at 09:30.",
    replyParent: {
      message_id: "M1",
      preview: "The deployment finished and the sandbox is idle again.",
      sender_display_name: "Planner",
    },
    replyToMessageId: "M1",
    senderName: "Reviewer",
    sentAtLabel: "09:51",
  }),
  threadEvent("M4", {
    body: "Change list is in artifacts/changes.md.",
    replyParent: {
      message_id: "M3",
      preview: "I put the review window at 09:30.",
      sender_display_name: "Reviewer",
    },
    replyToMessageId: "M3",
    sentAtLabel: "09:58",
  }),
];

function panelState(events: ChannelChatEventViewModel[]) {
  return {
    anchorMessageId: "M1",
    error: null,
    events,
    loading: false,
    onClose: vi.fn(),
    onRetry: vi.fn(),
  };
}

async function renderPanel(events: ChannelChatEventViewModel[]) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<ReplyThreadPanel interactionContext={interactionContext} canReply state={panelState(events)} />);
  });
  return { container, root };
}

describe("ReplyThreadPanel", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("states whose message the thread hangs from and how many answered it", async () => {
    const { container, root } = await renderPanel([ROOT, ...BRANCHING_REPLIES]);

    const head = container.querySelector(".reply-thread-panel-head");
    expect(head?.textContent).toContain("Reply history");
    expect(head?.textContent).toContain("Planner");
    expect(head?.textContent).toContain("09:41");
    expect(container.querySelector(".reply-thread-panel-count")?.textContent).toBe(
      "3 replies",
    );

    await act(async () => root.unmount());
  });

  it("renders the root at its own level, apart from the replies", async () => {
    const { container, root } = await renderPanel([ROOT, ...BRANCHING_REPLIES]);

    const rootSection = container.querySelector(".reply-thread-root");
    const repliesSection = container.querySelector(".reply-thread-replies");
    expect(
      [...(rootSection?.querySelectorAll("[data-chat-message-id]") ?? [])].map(
        (row) => (row as HTMLElement).dataset.chatMessageId,
      ),
    ).toEqual(["M1"]);
    expect(
      [...(repliesSection?.querySelectorAll("[data-chat-message-id]") ?? [])].map(
        (row) => (row as HTMLElement).dataset.chatMessageId,
      ),
    ).toEqual(["M2", "M3", "M4"]);

    await act(async () => root.unmount());
  });

  // Two answers to one ancestor keep their place in time rather than being filed
  // under whichever branch they hang from; what each answers is carried by its
  // own quote, and the root needs none because the panel is already about it.
  it("keeps every branch in one committed order and quotes only non-root parents", async () => {
    const { container, root } = await renderPanel([ROOT, ...BRANCHING_REPLIES]);

    const quotedRows = [
      ...container.querySelectorAll<HTMLElement>(".reply-thread-replies [data-chat-message-id]"),
    ].filter((row) => row.querySelector(".chat-reply-quote") !== null);

    expect(quotedRows.map((row) => row.dataset.chatMessageId)).toEqual(["M4"]);
    expect(quotedRows[0]?.querySelector(".chat-reply-quote")?.textContent).toContain(
      "Reviewer",
    );

    await act(async () => root.unmount());
  });

  it("says a thread has no replies rather than showing an empty replies section", async () => {
    const { container, root } = await renderPanel([ROOT]);

    expect(container.querySelector(".reply-thread-replies")).toBeNull();
    expect(container.querySelector(".reply-thread-empty")?.textContent).toBe("No replies yet");
    expect(container.querySelector(".reply-thread-panel-count")).toBeNull();

    await act(async () => root.unmount());
  });
});
