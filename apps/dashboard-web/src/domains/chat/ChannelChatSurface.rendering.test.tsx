// @vitest-environment jsdom

const interactionContext = { contextId: "job-1", api: { rootUrl: () => "https://backend.example", url: (path: string) => path, fetch: globalThis.fetch } };

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { ChannelChatSurface } from "./ChannelChatSurface";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";

// Counts every message row the flow builds, passing each call through, so the
// scenario below can state how many rows a keystroke rebuilds.
const rowBuilds = vi.hoisted(() => ({ count: 0 }));
vi.mock("./ChannelThread", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./ChannelThread")>();
  return {
    ...actual,
    renderMessageThreadRow: (
      ...args: Parameters<typeof actual.renderMessageThreadRow>
    ) => {
      rowBuilds.count += 1;
      return actual.renderMessageThreadRow(...args);
    },
  };
});

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { url: (path: string) => path },
  }),
}));

class InertObserver {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function messageEvent(ordinal: number): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: `Message ${ordinal}`,
    channel: "channel-1",
    id: `channel:message-${ordinal}`,
    interactionRequest: null,
    interactionLifecycle: null,
    interactionResponse: null,
    kind: ordinal % 2 === 0 ? "user" : "agent",
    messageId: `message-${ordinal}`,
    messageKind: "message",
    replyParent: null,
    replyToMessageId: null,
    senderAvatarLabel: "A",
    senderKey: "task-1",
    senderName: "Agent",
    sentAt: 1_000 + ordinal,
    sentAtLabel: "Now",
    originatingCodeRun: null,
    runInboxDeliveries: [],
    tagLabel: null,
    workItemIds: [],
  };
}

function setNativeValue(element: HTMLTextAreaElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
  setter?.call(element, value);
  element.dispatchEvent(new Event("input", { bubbles: true }));
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("ResizeObserver", InertObserver);
  vi.stubGlobal("IntersectionObserver", InertObserver);
  rowBuilds.count = 0;
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("ChannelChatSurface rendering", () => {
  it("rebuilds no conversation row for a keystroke in the composer", async () => {
    const events = Array.from({ length: 30 }, (_, ordinal) => messageEvent(ordinal));
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const onSelectReplyAnchor = vi.fn();
    await act(async () => {
      root.render(
        <ChannelChatSurface interactionContext={interactionContext}
          composer={{
            canAttach: false,
            disabled: false,
            draftScope: "conversation-1",
            error: null,
            onSend: vi.fn(),
            placeholder: "Type a message",
            sending: false,
            target: { connectionId: "connection-1", contextId: "job-1", channelId: "channel-1" },
          }}
          emptyState={<p>Empty thread.</p>}
          events={events}
          heading={null}
          historyExhausted={false}
          loading={false}
          onSelectReplyAnchor={onSelectReplyAnchor}
          processingState="idle"
          resetKey="job-1:task-1"
        />,
      );
    });
    expect(rowBuilds.count).toBe(events.length);
    const textarea = container.querySelector<HTMLTextAreaElement>(".task-chat-textarea");
    if (textarea === null) {
      throw new Error("The chat surface rendered no composer textarea");
    }
    expect(textarea.placeholder).toBe("");
    expect(textarea.getAttribute("aria-label")).toBe(t("chat.channelChatSurface.messageField"));

    for (const typed of ["S", "Sh", "Shi", "Ship"]) {
      await act(async () => {
        setNativeValue(textarea, typed);
      });
    }

    expect(textarea.value).toBe("Ship");
    expect(rowBuilds.count).toBe(events.length);

    await act(async () => {
      root.unmount();
    });
    container.remove();
  });
});
