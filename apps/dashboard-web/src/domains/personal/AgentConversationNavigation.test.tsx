// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
vi.mock("@/infra/eventSourceLifecycle", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/eventSourceLifecycle")>(),
  openManagedEventSource: (await import("../../../tests/support/mockEventStream")).mockEventStream,
}));

import { AgentConversation } from "./AgentConversation";
import type { ConversationRequest } from "@/app/workspaceShellStore";
vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ api: createApiClient("https://owner.example") }) };
});
vi.mock("@/domains/chat/ChannelChatSurface", () => ({ ChannelChatSurface: ({ scrollToMessageId, onMessageLocated }: { scrollToMessageId?: string | null; onMessageLocated: (messageId: string) => void }) => <section><output>{scrollToMessageId ?? "No pending location"}</output>{scrollToMessageId ? <button onClick={() => onMessageLocated(scrollToMessageId)}>Read located Message</button> : null}</section> }));
it("consumes a located external Message and can locate that same Message again", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("EventSource", EventSourceStub);
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => Response.json(String(input).endsWith("/seen") ? { channel_id: "recorded-channel", last_seen_info_message_id: "same-recorded-message" } : String(input).endsWith("/channels") ? [{ channel_id: "recorded-channel", created_at: 1, is_default: true }] : { messages: [], has_more: false, next_cursor: null, stream_cursor: "1" }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const target = { connectionId: "native", contextId: "owner", inferenceId: null };
  function View() {
    const [sequence, setSequence] = useState(1);
    const request: ConversationRequest = { target, sequence, focus: { kind: "message", channelId: "recorded-channel", messageId: "same-recorded-message" } };
    return <><main>Work body</main><button onClick={() => setSequence((value) => value + 1)}>Open cited Message</button><AgentConversation target={target} request={request} onNavigate={vi.fn()} /></>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><View /></QueryClientProvider>));
  await act(async () => { await vi.waitFor(() => expect(container.querySelector("output")?.textContent).toBe("same-recorded-message"), untilObserved); });
  const located = () => [...container.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent === "Read located Message");
  await act(async () => located()?.click());
  expect(container.querySelector("output")?.textContent).toBe("No pending location");
  await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
  expect(container.querySelector("output")?.textContent).toBe("same-recorded-message");
  await act(async () => located()?.click()); expect(container.querySelector("output")?.textContent).toBe("No pending location");
  expect(container.querySelector("main")?.textContent).toBe("Work body");
  await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
});
