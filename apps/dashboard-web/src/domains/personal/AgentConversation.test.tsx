// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { AgentConversation } from "./AgentConversation";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ api: createApiClient("https://owner.example") }) };
});
vi.mock("./WorkConversationRoute", () => ({ WorkConversationRoute: ({ target, focus, onNavigate, takeStarterPrompt }: { takeStarterPrompt?: () => string | undefined; target: ContextTarget; focus: ContextFocus | null; onNavigate: (target: ContextTarget, page: ContextPage, focus: ContextFocus) => void }) => {
  const channel = focus?.kind === "channel" || focus?.kind === "thread" || focus?.kind === "message" ? focus.channelId : "default";
  return <section data-channel={channel} data-starter={takeStarterPrompt?.()}><textarea aria-label={channel} /><span>{focus?.kind}</span><button onClick={() => onNavigate(target, "conversation", { kind: "channel", channelId: channel === "first" ? "second" : "first" })}>Switch channel</button><button onClick={() => onNavigate(target, "conversation", { kind: "thread", channelId: channel, messageId: "recorded-message" })}>Open thread</button><button onClick={() => onNavigate({ ...target, inferenceId: "run" }, "records", { kind: "code_run", codeRunId: "recorded-code-run" })}>CodeRun</button></section>;
} }));

it("keeps Channel drafts and thread focus in the rail while opening CodeRun evidence in the body", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json([{ channel_id: "first", created_at: 1, is_default: true }, { channel_id: "second", created_at: 2, is_default: false }]));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const target = { connectionId: "native", contextId: "work", inferenceId: null }; const navigate = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><AgentConversation target={target} onNavigate={navigate} /></QueryClientProvider>));
  await act(async () => { await vi.waitFor(() => expect(container.querySelector('[data-channel="first"]')).not.toBeNull(), untilObserved); });
  const first = container.querySelector<HTMLTextAreaElement>('[aria-label="first"]')!; first.value = "First draft";
  await act(async () => container.querySelector<HTMLButtonElement>('[data-channel="first"] button')?.click());
  const second = container.querySelector<HTMLTextAreaElement>('[aria-label="second"]')!; second.value = "Second draft";
  await act(async () => container.querySelector<HTMLButtonElement>('[data-channel="second"] button')?.click());
  expect(container.querySelector('[aria-label="first"]')).toBe(first); expect(first.value).toBe("First draft"); expect(second.value).toBe("Second draft");
  const thread = [...container.querySelectorAll<HTMLButtonElement>('[data-channel="first"] button')].find((item) => item.textContent === "Open thread");
  await act(async () => thread?.click()); expect(container.querySelector('[data-channel="first"] span')?.textContent).toBe("thread");
  expect(navigate).toHaveBeenCalledTimes(0);
  const codeRun = [...container.querySelectorAll<HTMLButtonElement>('[data-channel="first"] button')].find((item) => item.textContent === "CodeRun");
  await act(async () => codeRun?.click()); expect(navigate).toHaveBeenCalledWith({ ...target, inferenceId: "run" }, "records", { kind: "code_run", codeRunId: "recorded-code-run" });
  expect(fetch.mock.calls[0]?.[0]).toBe("https://owner.example/ui-api/v1/contexts/work/channels");
  await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks();
});


it("routes a starter to the canonical default conversation while retaining explicit channel focus", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json([{ channel_id: "first", created_at: 1, is_default: true }, { channel_id: "second", created_at: 2, is_default: false }]));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const target = { connectionId: "native", contextId: "personal", inferenceId: null };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  const render = (request: Parameters<typeof AgentConversation>[0]["request"]) => root.render(<QueryClientProvider client={client}><AgentConversation target={target} request={request} onNavigate={vi.fn()} /></QueryClientProvider>);
  try {
    await act(async () => render({ target, focus: null, sequence: 1, takeStarterPrompt: () => "Organize my files" }));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('[data-channel="first"]')?.getAttribute("data-starter")).toBe("Organize my files"), untilObserved); });
    await act(async () => render({ target, focus: { kind: "message", channelId: "second", messageId: "exact-message" }, sequence: 2 }));
    expect(container.querySelector<HTMLElement>('[data-channel="second"]')?.style.display).toBe("");
    expect(container.querySelector('[data-channel="second"] span')?.textContent).toBe("message");
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});
