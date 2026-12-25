// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { Activity, act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
vi.mock("@/infra/query/backendSectionQuery", () => ({ useConnectionBackendSectionQuery: () => ({ data: { access: { can_manage_devices: false } } }) }));
vi.mock("@/infra/eventSourceLifecycle", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/eventSourceLifecycle")>(),
  openManagedEventSource: (await import("../../../tests/support/mockEventStream")).mockEventStream,
}));

import { WorkConversationRoute } from "./WorkConversationRoute";
import { AgentPanel } from "@/shell/AgentPanel";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { InlineAgentPresentation } from "./agentPresentation";
import { t } from "@/infra/i18n/t";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { readIsChangedBy, readsOfFamilies } from "@/infra/query/eventFamilies";

vi.mock("@/app/useConnectionApi", async () => { const { createApiClient } = await import("@/infra/platform/apiClient"); const api = createApiClient("https://conversation"); return { useConnectionApi: () => ({ api }) }; });
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });
// The docked chat column; jsdom has no media queries, so it reads as wide.
const stubWideScreen = () => vi.stubGlobal("matchMedia", (query: string) => ({ matches: false, media: query, addEventListener: () => undefined, removeEventListener: () => undefined }));
const inAgentEntry = (conversation: ReactNode) => { stubWideScreen(); return <AgentPanel inline={false} title="Agent" focusRequest={0} status={null} choices={null} onClose={() => undefined}>{conversation}</AgentPanel>; };
const historyButton = (container: HTMLElement) => container.querySelector<HTMLButtonElement>(`.personal-agent-actions [aria-label="${t("personal.conversationHistory")}"]`);
async function openConversationHistory(container: HTMLElement) {
  await act(async () => { await vi.waitFor(() => expect(historyButton(container)).not.toBeNull(), untilObserved); });
  await act(async () => historyButton(container)?.click());
}


it("reconciles the first stream join and keeps newer reply counts while paging the thread", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  const listeners = new Map<string, (event: MessageEvent) => void>();
  const sources: EventSourceStub[] = [];
  class EventSourceStub {
    onopen: (() => void) | null = null;
    constructor() { sources.push(this); }
    addEventListener(name: string, listener: (event: MessageEvent) => void) { listeners.set(name, listener); }
    removeEventListener() {} close() {}
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const row = (id: string, position: number, count = 1) => ({ channel: "channel", message_id: id, observation_position: position, created_at: 1, data: { kind: "text", text: id }, attachments: [], inference_inbox_deliveries: [], meta: { name: "message.text", origin: null, reply_summary: { reply_count: count }, reply_parent: id.startsWith("reply-") ? { message_id: "outside-loaded-pages", preview: "Earlier question", sender_identity: { avatar_label: "O", display_name: "Operator", endpoint_id: "operator", endpoint_kind: "im", is_user: true, is_operator: true } } : null, sender_endpoint_id: "operator", sender_name: "User", sender_is_user: true, sender_identity: { avatar_label: "O", display_name: "Operator", endpoint_id: "operator", endpoint_kind: "im", is_user: true, is_operator: true } } });
  let position = 10;
  const requests: URL[] = [];
  let stopped = false;
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const url = new URL(String(input)); requests.push(url);
    if (url.pathname.endsWith("/personal-context")) return Response.json({ context_id: "owner", responsible: null });
    if (url.pathname.endsWith("/personal/delegations/target-workspace/active-item:cancel")) {
      expect(options?.method).toBe("POST");
      expect(url.searchParams.get("request_message_id")).toBe("root");
      stopped = true;
      return new Response(null, { status: 204 });
    }
    if (url.pathname.endsWith("/personal/delegations")) {
      expect(url.searchParams.getAll("request_message_id")).toEqual(["root"]);
      return Response.json([
        { request_message_id: "root", workspace_id: "target-workspace", work_item_id: "delegated-item", goal: "Check the invoice", phase: "completed" },
        { request_message_id: "root", workspace_id: "target-workspace", work_item_id: "active-item", goal: "Verify the amount", phase: stopped ? "cancelled" : "active" },
      ]);
    }
    if (url.pathname.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (url.pathname.endsWith("/messages")) return Response.json({ messages: [row("root", position, position === 10 ? 1 : 3)], has_more: false, next_cursor: null, stream_cursor: String(position) });
    if (url.pathname.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 1, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (url.pathname.endsWith("/reply-thread")) return Response.json({ root: row("root", position, 3), replies: [row(url.searchParams.has("cursor") ? "reply-201" : "reply-1", position)], has_more: !url.searchParams.has("cursor"), next_cursor: url.searchParams.has("cursor") ? null : "reply-200" });
    if (/\/contexts\/[^/]+$/.test(new URL(String(input)).pathname)) return Response.json({ context_id: new URL(String(input)).pathname.split("/").at(-1), layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Continue work", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const target = { connectionId: "native", contextId: "owner", inferenceId: null };
  const navigate = vi.fn();
  const view = (thread = false) => <QueryClientProvider client={client}><WorkConversationRoute target={target} focus={thread ? { kind: "thread", channelId: "channel", messageId: "root" } : null} onNavigate={navigate} /></QueryClientProvider>;
  try {
    await act(async () => root.render(view()));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".task-chat-textarea")).not.toBeNull(), untilObserved); });
    expect(container.querySelector(".chat-bubble-row [role=img]")?.getAttribute("aria-label")).toBe("You");
    const duplicateConversationHeadings = container.querySelectorAll(".personal-conversation h1, .personal-conversation h2, .agent-chat-head");
    expect(duplicateConversationHeadings).toHaveLength(0);
    const button = (label: string) => [...container.querySelectorAll("button")].find(item => item.textContent === label);
    await act(async () => { await vi.waitFor(() => expect(button("Check the invoice")).toBeDefined(), untilObserved); });
    await act(async () => button("Check the invoice")?.click());
    expect(navigate).toHaveBeenLastCalledWith({ connectionId: "native", contextId: "target-workspace", inferenceId: null }, "progress", { kind: "work_item", workItemId: "delegated-item" });
    await act(async () => button(t("personal.delegation.receipt"))?.click());
    expect(navigate).toHaveBeenLastCalledWith({ connectionId: "native", contextId: "target-workspace", inferenceId: null }, "progress", { kind: "receipt", workItemId: "delegated-item" });
    await act(async () => button(t("personal.delegation.cancel"))?.click());
    await act(async () => { await vi.waitFor(() => expect(button(t("personal.delegation.cancel"))).toBeUndefined(), untilObserved); });
    expect(stopped).toBe(true);
    position = 12;
    await act(async () => sources[0]?.onopen?.());
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".chat-bubble-reply-history")?.textContent).toBe("3"), untilObserved); });
    await act(async () => listeners.get("message_updated")?.(new MessageEvent("message_updated", { data: JSON.stringify(row("root", 11, 2)), lastEventId: "11" })));
    expect(container.querySelector(".chat-bubble-reply-history")?.textContent).toBe("3");
    expect(sources).toHaveLength(1);
    await act(async () => root.render(view(true)));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".reply-thread-panel")?.textContent).toContain("reply-1"), untilObserved); });
    expect(container.querySelector(".reply-thread-panel .chat-bubble-row [role=img]")?.getAttribute("aria-label")).toBe("You");
    expect(container.querySelector(".reply-thread-panel .chat-bubble .chat-reply-quote-sender")?.textContent).toBe("You");
    await act(async () => [...container.querySelectorAll<HTMLButtonElement>(".reply-thread-panel button")].find((button) => button.textContent === "Load more replies")?.click());
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".reply-thread-panel")?.textContent).toContain("reply-201"), untilObserved); });
    expect(requests.filter((url) => url.pathname.endsWith("/reply-thread")).map((url) => url.searchParams.get("cursor"))).toEqual([null, "reply-200"]);
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it.each(["succeeded", "failed", "cancelled"] as const)("keeps a settled %s Agent conversation sendable without a duplicate execution status", async (phase) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const sent: { path: string; body: unknown }[] = [];
  const recordedMessage = {
    channel: "selected-channel", message_id: "recorded-message", created_at: 1,
    data: { kind: "text", text: "Recorded question" }, attachments: [],
    inference_inbox_deliveries: [{ context_id: "owner", inference_id: "diagnostic-run", phase: "consumed", code_run_id: "exact-code-run", inference_failed: false }],
    meta: { name: "message.text", origin: null, sender_endpoint_id: "operator", sender_name: "User", sender_is_user: true, sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true } },
  };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (options?.method === "POST" && path.endsWith("/messages")) {
      sent.push({ path, body: JSON.parse(String(options.body)) });
      return Response.json({ message_id: "new-message" });
    }
    if (path.endsWith("/seen")) return Response.json({ channel_id: path.split("/").at(-2), last_seen_info_message_id: null });
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "default-channel", name: "", created_at: 1, is_default: true }, { channel_id: "selected-channel", name: "Selected conversation", created_at: 1, is_default: false }]);
    if (path.endsWith("/messages")) return Response.json({ messages: [recordedMessage], has_more: false, next_cursor: null, stream_cursor: "live" });
    if (path.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 1, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [{ context_id: "owner", inference_id: "terminal-run", name: "Last execution", phase, admitted_at: 1, started_at: 1, settled_at: 2 }] });
    if (/\/contexts\/[^/]+$/.test(new URL(String(input)).pathname)) return Response.json({ context_id: new URL(String(input)).pathname.split("/").at(-1), layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Continue work", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const navigate = vi.fn();
  const target = { connectionId: "native", contextId: "owner", inferenceId: null };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>{inAgentEntry(<WorkConversationRoute target={target} focus={{ kind: "channel", channelId: "selected-channel" }} onNavigate={navigate} />)}</QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".task-chat-textarea")).not.toBeNull(), untilObserved); });
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('[aria-label="Open the inference that read it"]')).not.toBeNull(), untilObserved); });
    expect(container.querySelectorAll('.personal-conversation > [role="status"]')).toHaveLength(0);
    const composer = container.querySelector<HTMLTextAreaElement>(".task-chat-textarea");
    expect(composer?.disabled).toBe(false);
    const channelTabs = [...container.querySelectorAll<HTMLButtonElement>(".personal-conversation-channels button")];
    expect(channelTabs.map(button => button.textContent)).toEqual([t("personal.views.conversation"), "Selected conversation"]);
    await act(async () => channelTabs[0]?.click());
    expect(navigate).toHaveBeenCalledWith(target, "conversation", { kind: "channel", channelId: "default-channel" });
    expect(container.querySelector(".channel-composer-recipient")?.textContent).toBe(t("personal.messageRecipient", { recipient: "Workspace" }));
    await act(async () => {
      if (composer === null) throw new Error("An open Agent conversation needs a composer");
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(composer, "Continue this conversation");
      composer.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => container.querySelector<HTMLButtonElement>(".task-chat-send")?.click());
    await act(async () => { await vi.waitFor(() => expect(sent).toEqual([{ path: "/ui-api/v1/contexts/owner/channels/selected-channel/messages", body: { message: "Continue this conversation", attachments: [], reply_to_message_id: null } }]), untilObserved); });
    await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="Open the inference that read it"]')?.click());
    expect(navigate).toHaveBeenCalledWith({ connectionId: "native", contextId: "owner", inferenceId: "diagnostic-run" }, "records", { kind: "inference" });
    await openConversationHistory(container);
    expect(container.querySelector(".personal-conversation-history")?.textContent).toContain("Recorded question");
    await act(async () => [...container.querySelectorAll<HTMLButtonElement>(".personal-conversation-history button")].find((button) => button.textContent?.includes("Recorded question"))?.click());
    expect(container.querySelector(".personal-conversation-history")).toBeNull();
    expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.disabled).toBe(false);
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it.each([
  { phase: "queued", pending: false, continuation: false, label: null },
  { phase: "running", pending: false, continuation: false, label: null },
  { phase: "waiting", pending: false, continuation: false, label: null },
  { phase: "running", pending: true, continuation: false, label: "Needs your decision" },
  { phase: null, pending: false, continuation: true, label: "Contactable · idle" },
  { phase: "succeeded", pending: false, continuation: true, label: "Contactable · idle" },
  { phase: "paused", pending: false, continuation: true, label: null },
  { phase: "succeeded", pending: true, continuation: true, label: "Needs your decision" },
] as const)("presents Agent state for $phase execution, pending=$pending, continuation=$continuation", async ({ phase, pending, continuation, label }) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const recordedMessage = { channel: "operator-channel", message_id: "recorded-input", created_at: 1, data: { kind: "text", text: "Continue the recorded request" }, attachments: [], inference_inbox_deliveries: [], meta: { name: "message.text", origin: null, sender_endpoint_id: "operator", sender_name: "User", sender_is_user: true, sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true } } };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "operator-channel", created_at: 1, is_default: true }]);
    if (path.endsWith("/messages")) return Response.json({ messages: [recordedMessage], has_more: false, next_cursor: null, stream_cursor: "live" });
    if (path.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 1, pending_requests: pending ? [{ context_id: "owner", channel_id: "operator-channel", message_id: "decision", title: "Approve next action", description: "Recorded approval", asked_at: 1 }] : [], attention_inference_id: null, continuation_conditions: continuation ? [{ event_id: "timer-event", source_message_id: "timer-message", next_fire_at: null, source: { kind: "timer", schedule: "every", seconds: 900, max_fires: 3 } }] : [], plan_counts: null, work_items: [], inferences: phase === null ? [] : [{ context_id: "owner", inference_id: "active-run", name: "Current execution", phase, admitted_at: 1, started_at: 1, settled_at: null }] });
    if (/\/contexts\/[^/]+$/.test(new URL(String(input)).pathname)) return Response.json({ context_id: new URL(String(input)).pathname.split("/").at(-1), layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Continue work", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")).not.toBeNull(), untilObserved); });
    expect(container.querySelector(".chat-composer-status .sr-only[role=\"status\"]") !== null).toBe((phase === "queued" || phase === "running" || phase === "waiting" || phase === "paused") && !pending);
    if (label === null || label === "Contactable · idle") expect(container.querySelector(".agent-processing-indicator")).toBeNull();
    else {
      await act(async () => { await vi.waitFor(() => expect(container.querySelector(".agent-processing-indicator > span")?.textContent).toBe(label), untilObserved); });
    }
    expect(container.querySelectorAll(".agent-processing-indicator .loading-indicator")).toHaveLength(0);
    expect(container.querySelector<HTMLTextAreaElement>(".task-chat-textarea")?.disabled).toBe(false);
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it.each([null, "missing-channel"])("keeps unavailable Channel selection distinct from empty message history (%s)", async (channelId) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const requests: string[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname; requests.push(path);
    if (path.endsWith("/channels") || path.endsWith("/events")) return Response.json([]);
    return Response.json({ context_id: "owner", observed_at: 1, cursor: "1", items: [] });
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner", inferenceId: null }} focus={channelId === null ? null : { kind: "channel", channelId }} onNavigate={vi.fn()} /></QueryClientProvider>));
  const statement = t(channelId === null ? "channels.rail.empty" : "personal.channelUnavailable");
  await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain(statement), untilObserved); });
  expect(requests.filter((path) => path.endsWith("/channels"))).toEqual(["/ui-api/v1/contexts/owner/channels"]);
  expect(requests.filter((path) => path.endsWith("/messages"))).toEqual([]);
  await act(async () => root.unmount()); client.clear();
});

it("pages and searches only the selected conversation history and clears an old-owner location", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const requests: URL[] = [];
  const message = (owner: string, id: string, text: string) => ({ channel: owner + "-channel", message_id: id, created_at: 1, data: { kind: "text", text }, attachments: [], inference_inbox_deliveries: [], meta: { name: "message.text", origin: null, sender_endpoint_id: "operator", sender_name: "User", sender_is_user: true, sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true } } });
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input)); requests.push(url); const owner = url.pathname.includes("/worker/") ? "worker" : "personal";
    if (url.pathname.endsWith("/seen")) return Response.json({ channel_id: owner + "-channel", last_seen_info_message_id: null });
    if (url.pathname.endsWith("/channels")) return Response.json([{ channel_id: owner + "-channel", created_at: 1, is_default: true }, { channel_id: owner + "-side", name: "Side", created_at: 2, is_default: false }]);
    if (url.pathname.endsWith("/messages")) {
      const older = url.searchParams.has("cursor");
      return Response.json({ messages: [message(owner, owner + (older ? "-older" : "-newest"), owner + (older ? " older source" : " newest source"))], has_more: owner === "worker" && !older, next_cursor: owner === "worker" && !older ? "older" : null, stream_cursor: "live" });
    }
    if (/\/contexts\/[^/]+$/.test(new URL(String(input)).pathname)) return Response.json({ context_id: new URL(String(input)).pathname.split("/").at(-1), layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Continue work", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const view = (contextId: string, visible = true) => <QueryClientProvider client={client}>{inAgentEntry(<Activity mode={visible ? "visible" : "hidden"}><WorkConversationRoute target={{ connectionId: "native", contextId, inferenceId: null }} focus={null} onNavigate={vi.fn()} /></Activity>)}</QueryClientProvider>;
  await act(async () => root.render(view("worker")));
  await openConversationHistory(container);
  expect(container.querySelector<HTMLElement>(".personal-conversation-chat")?.style.display).toBe("none");
  expect(container.querySelector(".personal-conversation-history-results")).not.toBeNull();
  await act(async () => { await vi.waitFor(() => expect(container.querySelector(".personal-conversation-history")?.textContent).toContain("worker newest source"), untilObserved); });
  const olderButton = () => [...container.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "Load older messages");
  await act(async () => { await vi.waitFor(() => expect(olderButton()).toBeDefined(), untilObserved); });
  await act(async () => olderButton()?.click());
  await act(async () => { await vi.waitFor(() => expect(container.querySelector(".personal-conversation-history")?.textContent).toContain("worker older source"), untilObserved); });
  const search = container.querySelector<HTMLInputElement>(".personal-conversation-history input")!;
  await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(search, "older"); search.dispatchEvent(new Event("input", { bubbles: true })); });
  const rows = [...container.querySelectorAll<HTMLButtonElement>(".personal-conversation-history button")].filter((item) => item.textContent?.includes("source"));
  expect(rows.map((item) => item.textContent)).toEqual([expect.stringContaining("worker older source")]);
  await act(async () => root.render(view("worker", false)));
  await act(async () => root.render(view("worker")));
  expect(container.querySelector<HTMLInputElement>(".personal-conversation-history input")?.value).toBe("older");
  await act(async () => rows[0]?.click());
  expect(container.querySelector(".personal-conversation-history")).toBeNull();
  await act(async () => root.render(view("personal")));
  await act(async () => { await vi.waitFor(() => expect(container.querySelector(".task-chat-textarea")).not.toBeNull(), untilObserved); });
  await openConversationHistory(container);
  await act(async () => { await vi.waitFor(() => expect(container.querySelector(".personal-conversation-history")?.textContent).toContain("personal newest source"), untilObserved); });
  expect(container.querySelector<HTMLInputElement>(".personal-conversation-history input")?.value).toBe("");
  expect([...container.querySelectorAll(".personal-conversation-history button")].map((item) => item.textContent).filter((text) => text?.includes("source"))).toEqual([expect.stringContaining("personal newest source")]);
  expect(new Set(requests.filter((url) => url.searchParams.get("cursor") === "older").map((url) => url.pathname))).toEqual(new Set(["/ui-api/v1/contexts/worker/channels/worker-channel/messages"]));
  await act(async () => root.unmount()); container.remove(); client.clear();
});

it.each(["stream-first", "http-first", "unknown-outcome"])("renders one canonical send across %s and retains retry identity", async (order) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  const listeners = new Map<string, (event: MessageEvent) => void>();
  class EventSourceStub {
    addEventListener(name: string, listener: (event: MessageEvent) => void) { listeners.set(name, listener); }
    removeEventListener() {} close() {}
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const row = { channel: "channel", message_id: "accepted", created_at: 1, data: { kind: "text", text: "Same visible message" }, attachments: [], inference_inbox_deliveries: [], meta: { name: "message.text", origin: null, sender_endpoint_id: "operator", sender_name: "User", sender_is_user: true, sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true } } };
  let complete: ((value: Response) => void) | undefined;
  let fail: ((reason: Error) => void) | undefined;
  let committed = false;
  const keys: (string | null)[] = [];
  let uploadCount = 0;
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/upload")) { uploadCount++; return Response.json({ filename: "evidence.txt", resource_id: "resource", size: 8, mime_type: "text/plain" }); }
    if (path.endsWith("/messages") && options?.method === "POST") {
      keys.push(new Headers(options.headers).get("Idempotency-Key"));
      if (keys.length > 1) return Response.json({ message_id: keys.at(-1) === keys[0] ? "accepted" : "distinct" });
      return new Promise<Response>((resolve, reject) => { complete = resolve; fail = reject; });
    }
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (path.endsWith("/messages")) return Response.json({ messages: committed ? [row] : [], has_more: false, next_cursor: null, stream_cursor: "cursor" });
    if (path.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 1, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(new URL(String(input)).pathname)) return Response.json({ context_id: new URL(String(input)).pathname.split("/").at(-1), layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Continue work", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const count = () => [...container.querySelectorAll(".chat-message-copy")].filter((node) => node.textContent === row.data.text).length;
  const view = (visible = true) => <QueryClientProvider client={client}><Activity mode={visible ? "visible" : "hidden"}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></Activity></QueryClientProvider>;
  try {
    await act(async () => root.render(view()));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".task-chat-textarea")).not.toBeNull(), untilObserved); });
    const textarea = container.querySelector<HTMLTextAreaElement>(".task-chat-textarea");
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(textarea, row.data.text); textarea?.dispatchEvent(new Event("input", { bubbles: true })); });
    if (order === "unknown-outcome") {
      const input = container.querySelector<HTMLInputElement>(".task-chat-file-input");
      Object.defineProperty(input, "files", { configurable: true, value: [new File(["evidence"], "evidence.txt", { type: "text/plain" })] });
      await act(async () => input?.dispatchEvent(new Event("change", { bubbles: true })));
    }
    await act(async () => container.querySelector<HTMLButtonElement>(".task-chat-send")?.click());
    if (order !== "http-first") {
      await act(async () => listeners.get("message")?.(new MessageEvent("message", { data: JSON.stringify(row) })));
      expect(count()).toBe(1);
    }
    if (order === "unknown-outcome") {
      await act(async () => fail?.(new Error("Connection lost after commit")));
      expect(count()).toBe(1);
      await act(async () => root.render(view(false)));
      await act(async () => root.render(view()));
      await act(async () => [...container.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent === t("personal.retry"))?.click());
      expect(keys).toHaveLength(2);
      expect(keys[1]).toBe(keys[0]);
      expect(uploadCount).toBe(1);
    } else await act(async () => complete?.(Response.json({ message_id: "accepted" })));
    committed = true;
    await act(async () => listeners.get("message")?.(new MessageEvent("message", { data: JSON.stringify(row) })));
    await act(async () => client.invalidateQueries());
    expect(count()).toBe(1);
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(textarea, row.data.text); textarea?.dispatchEvent(new Event("input", { bubbles: true })); });
    await act(async () => container.querySelector<HTMLButtonElement>(".task-chat-send")?.click());
    expect(keys.at(-1)).not.toBe(keys[0]);
    await act(async () => listeners.get("message")?.(new MessageEvent("message", { data: JSON.stringify({ ...row, message_id: "distinct" }) })));
    expect(count()).toBe(2);
  } finally { vi.useRealTimers(); await act(async () => root.unmount()); container.remove(); client.clear(); }
});


it("labels the actual composer with a human source name when its workspace detail is unavailable", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("EventSource", class { addEventListener() {} removeEventListener() {} close() {} });
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (path.endsWith("/messages")) return Response.json({ messages: [], has_more: false, next_cursor: null, stream_cursor: "empty" });
    if (path.endsWith("/progress")) return Response.json({ context_id: "opaque-owner", cursor: "1", observed_at: 1, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (path.endsWith("/personal-context")) return Response.json({ context_id: "personal" });
    return Response.json({ code: "unavailable", message: "Owner unavailable", detail: { context_id: "opaque-owner" }, request_id: "composer-owner" }, { status: 503 });
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "opaque-owner", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".channel-composer-recipient")?.textContent).toBe(t("personal.messageRecipient", { recipient: t("personal.unknownWorkSource") })), untilObserved); });
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it("offers Conversation history only with several channels", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  let channels = [{ channel_id: "one", created_at: 1, is_default: true }];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/channels")) return Response.json(channels);
    if (path.endsWith("/messages")) return Response.json({ messages: [], has_more: false, next_cursor: null, stream_cursor: "live" });
    if (/\/contexts\/[^/]+$/.test(path)) return Response.json({ context_id: path.split("/").at(-1), layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Continue work", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  stubWideScreen();
  const view = (key: string) => <QueryClientProvider client={client}><AgentPanel inline={false} title="Agent" focusRequest={0} status={null} choices={null} onClose={() => undefined}><WorkConversationRoute key={key} target={{ connectionId: "native", contextId: key, inferenceId: null }} focus={null} onNavigate={vi.fn()} /></AgentPanel></QueryClientProvider>;
  // The header holds the conversation's own action beside the close control, with no overflow menu.
  const headerButtons = () => [...container.querySelectorAll<HTMLButtonElement>(".personal-agent-actions button")];
  try {
    await act(async () => root.render(view("single")));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".personal-conversation")).not.toBeNull(), untilObserved); });
    expect(historyButton(container)).toBeNull();
    expect(headerButtons()).toHaveLength(1);
    expect(container.querySelector(".personal-agent-actions [aria-haspopup]")).toBeNull();
    channels = [...channels, { channel_id: "two", created_at: 2, is_default: false }];
    await act(async () => root.render(view("several")));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".personal-conversation-channels")).not.toBeNull(), untilObserved); });
    expect(headerButtons()).toHaveLength(2);
    expect(historyButton(container)?.getAttribute("aria-pressed")).toBe("false");
    await act(async () => historyButton(container)?.click());
    expect(historyButton(container)?.getAttribute("aria-pressed")).toBe("true");
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("preserves the initial unread divider while the visible messages advance the read cursor", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  const observers: { callback: IntersectionObserverCallback; targets: Set<Element> }[] = [];
  class IntersectionObserverStub {
    readonly targets = new Set<Element>();
    constructor(callback: IntersectionObserverCallback) { observers.push({ callback, targets: this.targets }); }
    observe(target: Element) { this.targets.add(target); }
    unobserve(target: Element) { this.targets.delete(target); }
    disconnect() { this.targets.clear(); }
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub); vi.stubGlobal("IntersectionObserver", IntersectionObserverStub);
  const agent = { avatar_label: "W", display_name: "Workspace", endpoint_id: "agent", endpoint_kind: "context", is_user: false };
  const message = (id: string, at: number) => ({ channel: "channel", message_id: id, created_at: at, data: { kind: "text", text: id }, attachments: [], inference_inbox_deliveries: [], meta: { name: "message.text", origin: null, sender_endpoint_id: "agent", sender_name: "Workspace", sender_is_user: false, sender_identity: agent } });
  let firstUnread: string | null = "unread-1";
  const seen: string[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/seen")) { const through = (JSON.parse(String(options?.body)) as { through_message_id: string }).through_message_id; seen.push(through); firstUnread = null; return Response.json({ channel_id: "channel", last_seen_info_message_id: through }); }
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "channel", name: "", created_at: 1, is_default: true, unread_count: firstUnread === null ? 0 : 2, first_unread_message_id: firstUnread }]);
    if (path.endsWith("/messages")) return Response.json({ messages: [message("unread-2", 3), message("unread-1", 2), message("read-1", 1)], has_more: false, next_cursor: null, stream_cursor: "live" });
    if (path.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 1, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(path)) return Response.json({ context_id: "owner", layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Continue work", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const target = { connectionId: "native", contextId: "owner", inferenceId: null };
  const rowOf = (id: string) => container.querySelector(`[data-chat-message-id="${id}"]`);
  const flowItemOf = (node: Element | null) => node?.closest("[data-flow-item-key]") ?? null;
  const report = (id: string, isIntersecting: boolean) => {
    const row = rowOf(id); const observer = observers.find(entry => row !== null && entry.targets.has(row));
    observer?.callback([{ target: row!, isIntersecting, intersectionRatio: isIntersecting ? 1 : 0, intersectionRect: row!.getBoundingClientRect(), rootBounds: null } as unknown as IntersectionObserverEntry], {} as IntersectionObserver);
  };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={target} focus={{ kind: "channel", channelId: "channel" }} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(rowOf("unread-2")).not.toBeNull(), untilObserved); });
    const divider = container.querySelector(".chat-flow-new-messages");
    expect(flowItemOf(divider)?.querySelector("[data-chat-message-id]")?.getAttribute("data-chat-message-id")).toBe("unread-1");
    expect(container.querySelectorAll(".chat-flow-new-messages")).toHaveLength(1);
    expect(Number(divider?.textContent?.match(/\d+/)?.[0])).toBe(2);
    expect(rowOf("unread-1")?.classList.contains("is-jump-target")).toBe(false);
    expect(container.querySelector(".agent-jump-unread-button")).not.toBeNull();
    expect([...container.querySelectorAll(".chat-flow-item.is-unread [data-chat-message-id]")].map(node => node.getAttribute("data-chat-message-id"))).toEqual(["unread-1", "unread-2"]);
    expect(seen).toEqual([]);

    await act(async () => { report("unread-2", true); await new Promise(resolve => setTimeout(resolve, 400)); report("unread-2", false); await new Promise(resolve => setTimeout(resolve, 900)); });
    expect(seen).toEqual([]);
    await act(async () => { report("unread-2", true); await new Promise(resolve => setTimeout(resolve, 1100)); });
    await act(async () => { await vi.waitFor(() => expect(seen).toEqual(["unread-2"]), untilObserved); });
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll(".chat-flow-item.is-unread")).toHaveLength(0), untilObserved); });
    expect(flowItemOf(container.querySelector(".chat-flow-new-messages"))?.querySelector("[data-chat-message-id]")?.getAttribute("data-chat-message-id")).toBe("unread-1");
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("introduces the empty Personal conversation in the inline presentation", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("IntersectionObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("EventSource", class { addEventListener() {} removeEventListener() {} close() {} });
  const fetch = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (path.endsWith("/messages")) return Response.json({ messages: [], has_more: false, next_cursor: null, stream_cursor: "empty" });
    if (path.endsWith("/progress")) return Response.json({ context_id: "personal", cursor: "1", observed_at: 1, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (path.endsWith("/personal-context")) return Response.json({ context_id: "personal", responsible: null });
    return Response.json({ context_id: "personal", layer: "workspace", parent_context_id: null, title: "Personal", instructions: "Help the owner", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
  });
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><InlineAgentPresentation inline><WorkConversationRoute target={{ connectionId: "native", contextId: "personal", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></InlineAgentPresentation></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => { expect(container.querySelector("textarea")).not.toBeNull(); expect(container.querySelector(".personal-first-use-guide")).not.toBeNull(); }, untilObserved); });
    const introduction = container.querySelector(".personal-first-use-guide")!;
    const textarea = container.querySelector("textarea")!;
    expect(introduction.querySelectorAll("h1")).toHaveLength(1);
    expect(container.querySelectorAll(".chat-starters button")).toHaveLength(4);
    expect(introduction.compareDocumentPosition(textarea) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><InlineAgentPresentation inline={false}><WorkConversationRoute target={{ connectionId: "native", contextId: "personal", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></InlineAgentPresentation></WorkspaceShellStoreProvider></QueryClientProvider>));
    expect(container.querySelector("textarea")).not.toBeNull();
    expect(container.querySelector(".personal-first-use-guide")).toBeNull();
    expect(container.querySelector(".surface-empty-state")).toBeNull();
    expect(container.querySelector("h1, h2, h3")).toBeNull();
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it.each([[Locale.EN, "You"], [Locale.ZH_CN, "你"]] as const)("names a workspace Agent Agent and the person once in %s", async (locale, you) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const previousLocale = getLocale();
  setLocale(locale);
  const message = (id: string, text: string, sender: Record<string, unknown>) => ({ channel: "channel", message_id: id, created_at: 1, data: { kind: "text", text }, attachments: [], inference_inbox_deliveries: [], meta: { name: "message.text", origin: null, reply_parent: null, sender_endpoint_id: sender.endpoint_id, sender_name: sender.display_name, sender_is_user: sender.is_user, sender_identity: sender } });
  const agent = { avatar_label: "A", display_name: "Assistant", endpoint_id: "context:owner", endpoint_kind: "context", context_id: "owner", is_user: false, is_operator: false };
  const person = { avatar_label: "O", display_name: "Operator", endpoint_id: "operator", endpoint_kind: "im", is_user: true, is_operator: true };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (path.endsWith("/messages")) return Response.json({ messages: [message("agent-says", "The release draft is ready.", agent), message("person-says", "Publish it.", person)], has_more: false, next_cursor: null, stream_cursor: "live" });
    if (path.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 1, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(path)) return Response.json({ context_id: path.split("/").at(-1), layer: "workspace", parent_context_id: null, title: "Release desk", instructions: "Publish the release", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: { endpoint_id: "context:owner", display_name: "Assistant", role: "Workspace agent", driver: { model_id: null, description: "" } } });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Publish it."), untilObserved); });
    const agentRow = [...container.querySelectorAll("[data-chat-bubble-kind]")].find((row) => row.textContent?.includes("The release draft is ready."));
    const personRow = [...container.querySelectorAll("[data-chat-bubble-kind]")].find((row) => row.textContent?.includes("Publish it."));
    await act(async () => { await vi.waitFor(() => expect(agentRow?.textContent).toContain(t("personal.personalAgent")), untilObserved); });
    const runtimeDefaultEndpointName = agent.display_name;
    expect(container.textContent).not.toContain(runtimeDefaultEndpointName);
    // The person is named once: by the avatar, with no written name beside it.
    const personMarks = personRow?.querySelectorAll(`[role="img"][aria-label="${you}"]`) ?? [];
    expect(personMarks).toHaveLength(1);
    const withoutAvatar = personRow?.cloneNode(true);
    if (!(withoutAvatar instanceof HTMLElement)) throw new Error("The person's row must render");
    withoutAvatar.querySelector(`[aria-label="${you}"]`)?.remove();
    expect(withoutAvatar.textContent).not.toContain(you);
  } finally { setLocale(previousLocale); await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("shows a Run failure directly after the message whose Run failed, before newer messages", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const message = {
    channel: "conversation", message_id: "moved-folder", created_at: 1,
    data: { kind: "text", text: "Are you still there? My folder moved." }, attachments: [],
    inference_inbox_deliveries: [{ context_id: "owner", inference_id: "failed-run", phase: "consumed", code_run_id: "first", inference_failed: true }],
    meta: { name: "message.text", origin: null, sender_endpoint_id: "operator", sender_name: "User", sender_is_user: true, sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true } },
  };
  const newer = {
    ...message, message_id: "newer", created_at: 3,
    data: { kind: "text", text: "Never mind, I will look myself." },
    inference_inbox_deliveries: [],
  };
  const failed = { context_id: "owner", inference_id: "failed-run", name: "Work in the folder", phase: "failed", admitted_at: 1, started_at: 1, settled_at: 2, failure: "The workspace folder is missing.", failure_cause: "runtime_fault" };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/seen")) return Response.json({ channel_id: "conversation", last_seen_info_message_id: null });
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "conversation", name: "", created_at: 1, is_default: true }]);
    if (path.endsWith("/messages")) return Response.json({ messages: [newer, message], has_more: false, next_cursor: null, stream_cursor: "live" });
    if (path.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 3, pending_requests: [], attention_inference_id: "failed-run", continuation_conditions: [], plan_counts: null, work_items: [], inferences: [failed] });
    if (/\/contexts\/[^/]+$/.test(path)) return Response.json({ context_id: "owner", layer: "workspace", parent_context_id: null, title: "Folder work", instructions: "Work inside my folder", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>{inAgentEntry(<WorkConversationRoute target={{ connectionId: "native", contextId: "owner", inferenceId: null }} focus={null} onNavigate={vi.fn()} />)}</QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".conversation-run-failure")).not.toBeNull(), untilObserved); });
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('[data-chat-message-id="newer"]')).not.toBeNull(), untilObserved); });
    const failure = container.querySelector(".conversation-run-failure");
    const sent = container.querySelector('[data-chat-message-id="moved-folder"]');
    const later = container.querySelector('[data-chat-message-id="newer"]');
    const follows = (first: Element | null, second: Element | null) => ((first?.compareDocumentPosition(second as Node) ?? 0) & Node.DOCUMENT_POSITION_FOLLOWING) === Node.DOCUMENT_POSITION_FOLLOWING;
    expect(follows(sent, failure)).toBe(true);
    expect(follows(failure, later)).toBe(true);
    // Directly after: the card sits in the failed message's own flow item.
    expect(failure?.closest(".chat-flow-item")).toBe(sent?.closest(".chat-flow-item"));
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("keeps a failed Run's note after its message while a newer message's Run works and after it succeeded", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const sender = { sender_endpoint_id: "operator", sender_name: "User", sender_is_user: true, sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true } };
  const failedMessage = {
    channel: "conversation", message_id: "failed-message", created_at: 1, attachments: [],
    data: { kind: "text", text: "Please do the thing." },
    inference_inbox_deliveries: [{ context_id: "owner", inference_id: "failed-run", phase: "consumed", code_run_id: "first", inference_failed: true }],
    meta: { name: "message.text", origin: null, ...sender },
  };
  const newer = {
    ...failedMessage, message_id: "newer-message", created_at: 3,
    data: { kind: "text", text: "Then do this instead." },
    inference_inbox_deliveries: [{ context_id: "owner", inference_id: "newer-run", phase: "consumed", code_run_id: "second", inference_failed: false }],
  };
  const failed = { context_id: "owner", inference_id: "failed-run", name: "The thing", phase: "failed", admitted_at: 1, started_at: 1, settled_at: 2, failure: "The model refused the request.", failure_cause: "runtime_fault" };
  let newerPhase: "running" | "succeeded" = "running";
  const requests: string[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname;
    requests.push(path);
    if (path.endsWith("/seen")) return Response.json({ channel_id: "conversation", last_seen_info_message_id: null });
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "conversation", name: "", created_at: 1, is_default: true }]);
    if (path.endsWith("/messages")) return Response.json({ messages: [newer, failedMessage], has_more: false, next_cursor: null, stream_cursor: "live" });
    if (path.endsWith("/inferences/failed-run")) return Response.json({ context_id: "owner", inference_id: "failed-run", cursor: "1", observed_at: 3, inference: failed, code_run_count: 1, turn_count: 1, failed_code_run_count: 1, active_code_run_count: 0, configuration: { lineage: [], settings: {}, setting_origins: [], plugins: [], secrets: [], permission_scopes: [] } });
    if (path.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 3, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [{ context_id: "owner", inference_id: "newer-run", name: "Instead", phase: newerPhase, admitted_at: 3, started_at: 3, settled_at: newerPhase === "succeeded" ? 4 : null }] });
    if (/\/contexts\/[^/]+$/.test(path)) return Response.json({ context_id: "owner", layer: "workspace", parent_context_id: null, title: "Failing chat", instructions: "Do the thing", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const follows = (first: Element | null, second: Element | null) => ((first?.compareDocumentPosition(second as Node) ?? 0) & Node.DOCUMENT_POSITION_FOLLOWING) === Node.DOCUMENT_POSITION_FOLLOWING;
  const expectNoteAfterFailedMessage = () => {
    const notes = container.querySelectorAll('.conversation-run-failure[data-run-id="failed-run"]');
    expect(notes).toHaveLength(1);
    const sent = container.querySelector('[data-chat-message-id="failed-message"]');
    const later = container.querySelector('[data-chat-message-id="newer-message"]');
    expect(notes[0]?.closest(".chat-flow-item")).toBe(sent?.closest(".chat-flow-item"));
    expect(follows(sent, notes[0])).toBe(true);
    expect(follows(notes[0], later)).toBe(true);
    // Newer work followed it, so the runtime no longer retries this Run; its records and diagnosis stay reachable.
    const labels = [...notes[0].querySelectorAll("button")].map((button) => button.textContent);
    expect(labels).not.toContain(t("personal.overview.tryAgain"));
    expect(labels).toEqual(expect.arrayContaining([t("personal.runFailure.details"), t("personal.runFailure.export")]));
  };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>{inAgentEntry(<WorkConversationRoute target={{ connectionId: "native", contextId: "owner", inferenceId: null }} focus={null} onNavigate={vi.fn()} />)}</QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('.conversation-run-failure[data-run-id="failed-run"] .run-failure-cause')).not.toBeNull(), untilObserved); });
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('[data-chat-message-id="newer-message"]')).not.toBeNull(), untilObserved); });
    expect(container.querySelector(".personal-conversation")?.getAttribute("data-run-phase")).toBe("running");
    expectNoteAfterFailedMessage();
    newerPhase = "succeeded";
    const progressReads = requests.filter((path) => path.endsWith("/progress")).length;
    await act(async () => { await client.invalidateQueries(); });
    await act(async () => { await vi.waitFor(() => expect(requests.filter((path) => path.endsWith("/progress")).length).toBeGreaterThan(progressReads), untilObserved); });
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".personal-conversation")?.getAttribute("data-run-phase")).toBe("succeeded"), untilObserved); });
    expectNoteAfterFailedMessage();
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("keeps a delegation to an unavailable workspace with the cause it cannot open", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const root = { channel: "channel", message_id: "root", observation_position: 1, created_at: 1, data: { kind: "text", text: "Check it" }, attachments: [], inference_inbox_deliveries: [], meta: { name: "message.text", origin: null, sender_endpoint_id: "operator", sender_name: "User", sender_is_user: true, sender_identity: { avatar_label: "O", display_name: "Operator", endpoint_id: "operator", endpoint_kind: "im", is_user: true, is_operator: true } } };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith("/personal-context")) return Response.json({ context_id: "owner", responsible: null });
    if (url.pathname.endsWith("/personal/delegations")) return Response.json([
      { request_message_id: "root", workspace_id: "notes", work_item_id: "open-item", goal: "Summarize the notes", phase: null, unavailable: { context_id: "notes", cause: "owner_failed", failure: "records_invalid", plugins: [] } },
      { request_message_id: "root", workspace_id: "notes", work_item_id: "ended-item", goal: "File the notes", phase: "completed", unavailable: { context_id: "notes", cause: null, failure: null, plugins: [] } },
    ]);
    if (url.pathname.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (url.pathname.endsWith("/messages")) return Response.json({ messages: [root], has_more: false, next_cursor: null, stream_cursor: "1" });
    if (url.pathname.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 1, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(url.pathname)) return Response.json({ context_id: url.pathname.split("/").at(-1), layer: "workspace", parent_context_id: null, title: "Notes", instructions: "Keep notes", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const view = createRoot(container);
  const target = { connectionId: "native", contextId: "owner", inferenceId: null };
  try {
    await act(async () => view.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><WorkConversationRoute target={target} focus={null} onNavigate={vi.fn()} /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".context-unavailable-cause")).not.toBeNull(), untilObserved); });
    const text = container.textContent ?? "";
    expect(text).toContain("Summarize the notes");
    expect(text).toContain("its stored records did not pass validation");
    expect(text).toContain("File the notes");
    expect(text).toContain(t("personal.delegation.phase.completed"));
    expect(text).toContain(t("personal.delegation.unavailable"));
    const labels = [...container.querySelectorAll("button")].map(button => button.textContent);
    expect(labels).not.toContain(t("personal.delegation.cancel"));
    expect(labels).not.toContain(t("personal.delegation.receipt"));
  } finally { await act(async () => view.unmount()); container.remove(); client.clear(); }
});

it("defaults to conversation-only and switches to full activity with paged CodeRuns that open detail", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub); vi.stubGlobal("EventSource", EventSourceStub);
  const requests: URL[] = [];
  const message = (id: string, text: string, createdAt: number) => ({
    channel: "channel",
    message_id: id,
    created_at: createdAt,
    data: { kind: "text", text },
    attachments: [],
    inference_inbox_deliveries: [],
    meta: {
      name: "message.text",
      origin: null,
      sender_endpoint_id: "operator",
      sender_name: "User",
      sender_is_user: true,
      sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true },
    },
  });
  const m1 = message("m-1", "Check the ledger", 10);
  const m2 = message("m-2", "Ledger looks good", 30);
  const codeRunItem = {
    kind: "code_run",
    order_key: 20,
    recorded_at: 20,
    group_duration_ms: 420,
    code_run: {
      context_id: "owner",
      code_run_id: "cr-ledger-1",
      inference_id: "inf-ledger",
      number: 1,
      origin: "inference",
      wake_kind: "message",
      status: "succeeded",
      title: "Inspect ledger records",
      head_call: "ledger.read()",
      submitted_at: 20,
      started_at: 20,
      settled_at: 20.42,
      execution_ms: 420,
      operations: [],
      work_item_transitions: [],
      namespace_change_counts: { variables: 1, functions: 0, handles: 0 },
    },
  };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    requests.push(url);
    if (url.pathname.endsWith("/seen")) return Response.json({ channel_id: "channel", last_seen_info_message_id: null });
    if (url.pathname.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (url.pathname.endsWith("/messages")) {
      return Response.json({ messages: [m2, m1], has_more: false, next_cursor: null, stream_cursor: "live" });
    }
    if (url.pathname.endsWith("/activity")) {
      return Response.json({
        items: [
          { kind: "message", order_key: 30, recorded_at: 30, message: m2 },
          codeRunItem,
          { kind: "message", order_key: 10, recorded_at: 10, message: m1 },
        ],
        has_more: false,
        next_cursor: null,
        stream_cursor: "live",
      });
    }
    if (url.pathname.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 30, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(url.pathname)) return Response.json({ context_id: "owner", layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Check ledger", lifecycle: "open", revision: 1, cursor: "1", observed_at: 30, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const navigate = vi.fn();
  const target = { connectionId: "native", contextId: "owner", inferenceId: null };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={target} focus={null} onNavigate={navigate} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Ledger looks good"), untilObserved); });
    const densitySwitch = container.querySelector<HTMLButtonElement>('[role="switch"]');
    expect(densitySwitch).not.toBeNull();
    expect(densitySwitch?.getAttribute("aria-checked")).toBe("false");
    expect(container.querySelector('[data-flow-row-kind="code_run"]')).toBeNull();
    expect(requests.some((url) => url.pathname.endsWith("/activity"))).toBe(false);

    await act(async () => { densitySwitch?.click(); });
    await act(async () => {
      await vi.waitFor(
        () => expect(container.querySelector('[data-flow-row-kind="code_run"]')).not.toBeNull(),
        untilObserved,
      );
    });
    expect(requests.some((url) => url.pathname.endsWith("/activity"))).toBe(true);
    expect(requests.filter((url) => url.pathname.endsWith("/messages")).every((url) => !url.searchParams.has("include_activity"))).toBe(true);
    const items = Array.from(container.querySelectorAll<HTMLElement>("[data-chat-message-id], [data-flow-row-kind]"));
    expect(items.map((el) => el.dataset.chatMessageId ?? el.dataset.flowRowKind)).toEqual([
      "m-1",
      "code_run",
      "m-2",
    ]);
    const codeRunButton = container.querySelector<HTMLButtonElement>('button[data-flow-row-kind="code_run"]');
    expect(codeRunButton?.textContent).toContain("Inspect ledger records");
    expect(codeRunButton?.textContent).toContain("ledger.read()");
    await act(async () => { codeRunButton?.click(); });
    expect(navigate).toHaveBeenCalledWith(
      { connectionId: "native", contextId: "owner", inferenceId: "inf-ledger" },
      "records",
      { kind: "code_run", codeRunId: "cr-ledger-1" },
    );
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("pages older full-activity CodeRuns with equal timestamps in server order", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  const intersectionObservers: { callback: IntersectionObserverCallback; targets: Set<Element> }[] = [];
  class IntersectionObserverStub {
    readonly targets = new Set<Element>();
    constructor(callback: IntersectionObserverCallback) { intersectionObservers.push({ callback, targets: this.targets }); }
    observe(target: Element) { this.targets.add(target); }
    unobserve(target: Element) { this.targets.delete(target); }
    disconnect() { this.targets.clear(); }
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", EventSourceStub);
  vi.stubGlobal("IntersectionObserver", IntersectionObserverStub);
  const requests: URL[] = [];
  const message = (id: string, text: string, createdAt: number) => ({
    channel: "channel",
    message_id: id,
    created_at: createdAt,
    data: { kind: "text", text },
    attachments: [],
    inference_inbox_deliveries: [],
    meta: {
      name: "message.text",
      origin: null,
      sender_endpoint_id: "operator",
      sender_name: "User",
      sender_is_user: true,
      sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true },
    },
  });
  const mOld = message("m-old", "Earlier prompt", 10);
  const mNew = message("m-new", "Latest reply", 10);
  const olderRun = {
    kind: "code_run",
    order_key: 15,
    recorded_at: 10,
    group_duration_ms: null,
    code_run: {
      context_id: "owner",
      code_run_id: "cr-older",
      inference_id: "inf-1",
      number: 1,
      origin: "inference",
      wake_kind: "message",
      status: "succeeded",
      title: "Older execution",
      head_call: "older.run()",
      submitted_at: 10,
      started_at: 10,
      settled_at: 10.1,
      execution_ms: 100,
      operations: [],
      work_item_transitions: [],
      namespace_change_counts: { variables: 1, functions: 0, handles: 0 },
    },
  };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    requests.push(url);
    if (url.pathname.endsWith("/seen")) return Response.json({ channel_id: "channel", last_seen_info_message_id: null });
    if (url.pathname.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (url.pathname.endsWith("/messages")) {
      return Response.json({ messages: [mNew], has_more: true, next_cursor: "msg-page-2", stream_cursor: "live" });
    }
    if (url.pathname.endsWith("/activity")) {
      const cursor = url.searchParams.get("cursor");
      if (cursor === "activity:v1:20:20") {
        return Response.json({
          items: [olderRun, { kind: "message", order_key: 10, recorded_at: 10, message: mOld }],
          has_more: false,
          next_cursor: null,
          stream_cursor: "live",
        });
      }
      return Response.json({
        items: [{ kind: "message", order_key: 20, recorded_at: 10, message: mNew }],
        has_more: true,
        next_cursor: "activity:v1:20:20",
        stream_cursor: "live",
      });
    }
    if (url.pathname.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 10, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(url.pathname)) return Response.json({ context_id: "owner", layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Run", lifecycle: "open", revision: 1, cursor: "1", observed_at: 10, application_count: 0, responsible: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Latest reply"), untilObserved); });
    await act(async () => { container.querySelector<HTMLButtonElement>('[role="switch"]')?.click(); });
    await act(async () => {
      await vi.waitFor(() => expect(container.querySelector(".agent-thread-older-sentinel")).not.toBeNull(), untilObserved);
    });
    const sentinel = container.querySelector(".agent-thread-older-sentinel")!;
    await act(async () => {
      for (const observer of intersectionObservers) {
        if (observer.targets.has(sentinel)) {
          observer.callback([{ isIntersecting: true, target: sentinel } as unknown as IntersectionObserverEntry], {} as IntersectionObserver);
        }
      }
    });
    await act(async () => {
      await vi.waitFor(() => expect(container.textContent).toContain("Older execution"), untilObserved);
    });
    const items = Array.from(container.querySelectorAll<HTMLElement>("[data-chat-message-id], [data-flow-row-kind]"));
    expect(items.map((el) => el.dataset.chatMessageId ?? el.dataset.flowRowKind)).toEqual([
      "m-old",
      "code_run",
      "m-new",
    ]);
    expect(
      requests.some(
        (url) =>
          url.pathname.endsWith("/activity") &&
          url.searchParams.get("cursor") === "activity:v1:20:20",
      ),
    ).toBe(true);
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("updates live when a CodeRun starts and settles without posting a message, and keeps older pages gap-free and duplicate-free when new runs arrive", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  const intersectionObservers: { callback: IntersectionObserverCallback; targets: Set<Element> }[] = [];
  class IntersectionObserverStub {
    readonly targets = new Set<Element>();
    constructor(callback: IntersectionObserverCallback) { intersectionObservers.push({ callback, targets: this.targets }); }
    observe(target: Element) { this.targets.add(target); }
    unobserve(target: Element) { this.targets.delete(target); }
    disconnect() { this.targets.clear(); }
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", EventSourceStub);
  vi.stubGlobal("IntersectionObserver", IntersectionObserverStub);

  const msg = (id: string, text: string, createdAt: number) => ({
    channel: "channel",
    message_id: id,
    created_at: createdAt,
    data: { kind: "text", text },
    attachments: [],
    inference_inbox_deliveries: [],
    meta: {
      name: "message.text",
      origin: null,
      sender_endpoint_id: "operator",
      sender_name: "User",
      sender_is_user: true,
      sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true },
    },
  });
  const makeRun = (
    id: string,
    orderKey: number,
    recordedAt: number,
    title: string,
    status: "running" | "succeeded",
  ) => ({
    kind: "code_run" as const,
    order_key: orderKey,
    recorded_at: recordedAt,
    group_duration_ms: null,
    code_run: {
      context_id: "owner",
      code_run_id: id,
      inference_id: "inf-live",
      number: orderKey,
      origin: "inference" as const,
      wake_kind: "code" as const,
      status,
      title,
      head_call: `${id}()`,
      submitted_at: recordedAt,
      started_at: recordedAt,
      settled_at: status === "succeeded" ? recordedAt + 0.2 : null,
      execution_ms: status === "succeeded" ? 200 : null,
      operations: [],
      work_item_transitions: [],
      namespace_change_counts:
        status === "succeeded" ? { variables: 1, functions: 0, handles: 0 } : null,
    },
  });

  const m1 = msg("m-1", "Start work", 10);
  const m2 = msg("m-2", "First answer", 20);
  // Newest-first server log, paged at 2 items per page.
  let serverActivity: unknown[] = [
    { kind: "message", order_key: 20, recorded_at: 20, message: m2 },
    makeRun("cr-1", 15, 15, "Initial check", "succeeded"),
    { kind: "message", order_key: 10, recorded_at: 10, message: m1 },
  ];

  const pageSlice = (cursor: string | null) => {
    const start = cursor === null ? 0 : Number(cursor.replace("offset:", ""));
    const items = serverActivity.slice(start, start + 2);
    const nextOffset = start + items.length;
    const hasMore = nextOffset < serverActivity.length;
    return {
      items,
      has_more: hasMore,
      next_cursor: hasMore ? `offset:${nextOffset}` : null,
      stream_cursor: String(serverActivity.length),
    };
  };

  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith("/seen")) return Response.json({ channel_id: "channel", last_seen_info_message_id: null });
    if (url.pathname.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (url.pathname.endsWith("/messages")) {
      return Response.json({ messages: [m2, m1], has_more: false, next_cursor: null, stream_cursor: "2" });
    }
    if (url.pathname.endsWith("/activity")) {
      return Response.json(pageSlice(url.searchParams.get("cursor")));
    }
    if (url.pathname.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 20, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(url.pathname)) return Response.json({ context_id: "owner", layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Live test", lifecycle: "open", revision: 1, cursor: "1", observed_at: 20, application_count: 0, responsible: null });
    return Response.json({});
  })));

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const invalidateCodeRuns = async () => {
    const reads = readsOfFamilies(["code_runs"]);
    await client.invalidateQueries({
      predicate: (query) => readIsChangedBy(query.queryKey, "native", reads),
    });
  };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("First answer"), untilObserved); });
    // Switch to full detail.
    await act(async () => { container.querySelector<HTMLButtonElement>('[role="switch"]')?.click(); });
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Initial check"), untilObserved); });

    // Load older page (contains m-1).
    const sentinel = container.querySelector(".agent-thread-older-sentinel")!;
    await act(async () => {
      for (const observer of intersectionObservers) {
        if (observer.targets.has(sentinel)) {
          observer.callback([{ isIntersecting: true, target: sentinel } as unknown as IntersectionObserverEntry], {} as IntersectionObserver);
        }
      }
    });
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Start work"), untilObserved); });

    // 1) A silent-to-chat CodeRun starts (posts NO message); code_runs family refreshes full activity live.
    serverActivity = [
      makeRun("cr-live-1", 30, 30, "Background inspection", "running"),
      ...serverActivity,
    ];
    await act(async () => { await invalidateCodeRuns(); });
    await act(async () => {
      await vi.waitFor(() => expect(container.querySelector('[data-code-run-running="true"]')).not.toBeNull(), untilObserved);
    });
    expect(container.textContent).toContain("Background inspection");

    // 2) The same CodeRun settles (still posts NO message) AND two more runs arrive,
    // displacing the previous head off page 1 (page size 2).
    serverActivity = [
      makeRun("cr-live-3", 50, 50, "Third background pass", "succeeded"),
      makeRun("cr-live-2", 40, 40, "Second background pass", "succeeded"),
      makeRun("cr-live-1", 30, 30, "Background inspection", "succeeded"),
      { kind: "message", order_key: 20, recorded_at: 20, message: m2 },
      makeRun("cr-1", 15, 15, "Initial check", "succeeded"),
      { kind: "message", order_key: 10, recorded_at: 10, message: m1 },
    ];
    await act(async () => { await invalidateCodeRuns(); });
    await act(async () => {
      await vi.waitFor(() => expect(container.querySelector(".step-group-head")).not.toBeNull(), untilObserved);
    });
    // Open the 3-run group and confirm zero running marks, zero gaps, zero duplicates.
    await act(async () => { container.querySelector<HTMLButtonElement>(".step-group-head")?.click(); });
    await act(async () => {
      await vi.waitFor(() => expect(container.textContent).toContain("Third background pass"), untilObserved);
    });
    expect(container.querySelector('[data-code-run-running="true"]')).toBeNull();
    const titles = Array.from(container.querySelectorAll<HTMLElement>(".fint")).map((el) => el.textContent);
    expect(titles).toEqual([
      "Initial check",
      "Background inspection",
      "Second background pass",
      "Third background pass",
    ]);
    const messageIds = Array.from(container.querySelectorAll<HTMLElement>("[data-chat-message-id]")).map(
      (el) => el.dataset.chatMessageId,
    );
    expect(messageIds).toEqual(["m-1", "m-2"]);
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("continues automatically across empty has_more activity pages on open and when paging older history", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  const intersectionObservers: { callback: IntersectionObserverCallback; targets: Set<Element> }[] = [];
  class IntersectionObserverStub {
    readonly targets = new Set<Element>();
    constructor(callback: IntersectionObserverCallback) { intersectionObservers.push({ callback, targets: this.targets }); }
    observe(target: Element) { this.targets.add(target); }
    unobserve(target: Element) { this.targets.delete(target); }
    disconnect() { this.targets.clear(); }
  }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", EventSourceStub);
  vi.stubGlobal("IntersectionObserver", IntersectionObserverStub);

  const msg = (id: string, text: string, createdAt: number) => ({
    channel: "channel",
    message_id: id,
    created_at: createdAt,
    data: { kind: "text", text },
    attachments: [],
    inference_inbox_deliveries: [],
    meta: {
      name: "message.text",
      origin: null,
      sender_endpoint_id: "operator",
      sender_name: "User",
      sender_is_user: true,
      sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true },
    },
  });
  const makeRun = (id: string, orderKey: number, recordedAt: number, title: string) => ({
    kind: "code_run" as const,
    order_key: orderKey,
    recorded_at: recordedAt,
    group_duration_ms: null,
    code_run: {
      context_id: "owner",
      code_run_id: id,
      inference_id: "inf-sparse",
      number: orderKey,
      origin: "inference" as const,
      wake_kind: "code" as const,
      status: "succeeded" as const,
      title,
      head_call: `${id}()`,
      submitted_at: recordedAt,
      started_at: recordedAt,
      settled_at: recordedAt + 0.1,
      execution_ms: 100,
      operations: [],
      work_item_transitions: [],
      namespace_change_counts: { variables: 1, functions: 0, handles: 0 },
    },
  });

  const mOld = msg("m-old", "Earlier question", 10);
  const mNew = msg("m-new", "Latest question", 30);
  const activityCursors: (string | null)[] = [];

  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith("/seen")) return Response.json({ channel_id: "channel", last_seen_info_message_id: null });
    if (url.pathname.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (url.pathname.endsWith("/messages")) {
      return Response.json({ messages: [mNew], has_more: true, next_cursor: "m-new", stream_cursor: "10" });
    }
    if (url.pathname.endsWith("/activity")) {
      const cursor = url.searchParams.get("cursor");
      activityCursors.push(cursor);
      if (cursor === null) {
        return Response.json({ items: [], has_more: true, next_cursor: "scan:1", stream_cursor: "10" });
      }
      if (cursor === "scan:1") {
        return Response.json({
          items: [
            { kind: "message", order_key: 30, recorded_at: 30, message: mNew },
            makeRun("cr-new", 25, 25, "Recent channel run"),
          ],
          has_more: true,
          next_cursor: "scan:2",
          stream_cursor: "10",
        });
      }
      if (cursor === "scan:2") {
        return Response.json({ items: [], has_more: true, next_cursor: "scan:3", stream_cursor: "10" });
      }
      return Response.json({
        items: [
          makeRun("cr-old", 15, 15, "Older channel run"),
          { kind: "message", order_key: 10, recorded_at: 10, message: mOld },
        ],
        has_more: false,
        next_cursor: null,
        stream_cursor: "10",
      });
    }
    if (url.pathname.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 30, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(url.pathname)) return Response.json({ context_id: "owner", layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Sparse scan", lifecycle: "open", revision: 1, cursor: "1", observed_at: 30, application_count: 0, responsible: null });
    return Response.json({});
  })));

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Latest question"), untilObserved); });
    // Open full detail: page 0 is empty with has_more=true, so the reader must advance to scan:1 by itself.
    await act(async () => { container.querySelector<HTMLButtonElement>('[role="switch"]')?.click(); });
    await act(async () => {
      await vi.waitFor(() => expect(container.textContent).toContain("Recent channel run"), untilObserved);
    });
    expect(activityCursors).toEqual([null, "scan:1"]);

    // Trigger older history load: scan:2 is empty with has_more=true, so the reader must advance to scan:3 by itself.
    const sentinel = container.querySelector(".agent-thread-older-sentinel")!;
    await act(async () => {
      for (const observer of intersectionObservers) {
        if (observer.targets.has(sentinel)) {
          observer.callback([{ isIntersecting: true, target: sentinel } as unknown as IntersectionObserverEntry], {} as IntersectionObserver);
        }
      }
    });
    await act(async () => {
      await vi.waitFor(() => expect(container.textContent).toContain("Earlier question"), untilObserved);
    });
    expect(activityCursors).toEqual([null, "scan:1", "scan:2", "scan:3"]);
    // cr-old and cr-new are adjacent across the skipped empty page, forming one collapsed group.
    await act(async () => { container.querySelector<HTMLButtonElement>(".step-group-head")?.click(); });
    await act(async () => {
      await vi.waitFor(() => expect(container.textContent).toContain("Older channel run"), untilObserved);
    });
    const titles = Array.from(container.querySelectorAll<HTMLElement>(".fint")).map((el) => el.textContent);
    expect(titles).toEqual(["Older channel run", "Recent channel run"]);
    const messageIds = Array.from(container.querySelectorAll<HTMLElement>("[data-chat-message-id]")).map(
      (el) => el.dataset.chatMessageId,
    );
    expect(messageIds).toEqual(["m-old", "m-new"]);
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("fills an unfilled conversation view across sparse has_more activity pages without scrolling, stopping when filled or at the end", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  // IntersectionObserver never fires on its own here: nothing can be scrolled when 2 items do not fill the view.
  class InertIntersectionObserverStub { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", EventSourceStub);
  vi.stubGlobal("IntersectionObserver", InertIntersectionObserverStub);

  const VIEWPORT_HEIGHT = 600;
  const offsetHeightSpy = vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(function (this: HTMLElement) {
    return this.hasAttribute("data-flow-item-key") ? 96 : 0;
  });
  const clientHeightSpy = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(function (this: HTMLElement) {
    return this.classList.contains("agent-thread-viewport") ? VIEWPORT_HEIGHT : 0;
  });
  const scrollHeightSpy = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) {
    if (!this.classList.contains("agent-thread-viewport")) return 0;
    const windowEl = this.querySelector<HTMLElement>(".chat-flow-window");
    const height = windowEl ? Number.parseInt(windowEl.style.height, 10) || 0 : 0;
    return Math.max(VIEWPORT_HEIGHT, height);
  });

  const msg = (id: string, text: string, createdAt: number) => ({
    channel: "channel",
    message_id: id,
    created_at: createdAt,
    data: { kind: "text", text },
    attachments: [],
    inference_inbox_deliveries: [],
    meta: {
      name: "message.text",
      origin: null,
      sender_endpoint_id: "operator",
      sender_name: "User",
      sender_is_user: true,
      sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true },
    },
  });
  const makeRun = (id: string, orderKey: number, recordedAt: number, title: string) => ({
    kind: "code_run" as const,
    order_key: orderKey,
    recorded_at: recordedAt,
    group_duration_ms: null,
    code_run: {
      context_id: "owner",
      code_run_id: id,
      inference_id: "inf-sparse",
      number: orderKey,
      origin: "inference" as const,
      wake_kind: "code" as const,
      status: "succeeded" as const,
      title,
      head_call: `${id}()`,
      submitted_at: recordedAt,
      started_at: recordedAt,
      settled_at: recordedAt + 0.1,
      execution_ms: 100,
      operations: [],
      work_item_transitions: [],
      namespace_change_counts: { variables: 1, functions: 0, handles: 0 },
    },
  });

  const mTop = msg("m-top", "Newest prompt", 100);
  const mMid = msg("m-mid", "Second sparse prompt", 80);
  const fillerMessages = Array.from({ length: 6 }, (_, idx) =>
    msg(`m-fill-${idx}`, `Filler message ${idx}`, 60 - idx * 5),
  );
  const mShortEnd = msg("m-short-end", "Short history end", 50);

  const cursorsByContext = new Map<string, (string | null)[]>();
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    const ctxMatch = /\/contexts\/([^/]+)/.exec(url.pathname);
    const ctxId = ctxMatch?.[1] ?? "owner";
    if (url.pathname.endsWith("/seen")) return Response.json({ channel_id: "channel", last_seen_info_message_id: null });
    if (url.pathname.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (url.pathname.endsWith("/messages")) {
      return Response.json({ messages: [mTop], has_more: false, next_cursor: null, stream_cursor: "10" });
    }
    if (url.pathname.endsWith("/activity")) {
      const cursor = url.searchParams.get("cursor");
      const list = cursorsByContext.get(ctxId) ?? [];
      list.push(cursor);
      cursorsByContext.set(ctxId, list);
      if (ctxId === "owner-short") {
        if (cursor === null) {
          return Response.json({
            items: [
              { kind: "message", order_key: 100, recorded_at: 100, message: mTop },
              makeRun("cr-short-1", 95, 95, "Short run 1"),
            ],
            has_more: true,
            next_cursor: "short:1",
            stream_cursor: "10",
          });
        }
        return Response.json({
          items: [
            makeRun("cr-short-2", 60, 60, "Short run 2"),
            { kind: "message", order_key: 50, recorded_at: 50, message: mShortEnd },
          ],
          has_more: false,
          next_cursor: null,
          stream_cursor: "10",
        });
      }
      if (cursor === null) {
        return Response.json({
          items: [
            { kind: "message", order_key: 100, recorded_at: 100, message: mTop },
            makeRun("cr-1", 95, 95, "First sparse run"),
          ],
          has_more: true,
          next_cursor: "scan:1",
          stream_cursor: "10",
        });
      }
      if (cursor === "scan:1") {
        return Response.json({
          items: [
            { kind: "message", order_key: 80, recorded_at: 80, message: mMid },
            makeRun("cr-2", 75, 75, "Second sparse run"),
          ],
          has_more: true,
          next_cursor: "scan:2",
          stream_cursor: "10",
        });
      }
      if (cursor === "scan:2") {
        return Response.json({
          items: fillerMessages.map((m, idx) => ({
            kind: "message",
            order_key: 60 - idx * 5,
            recorded_at: 60 - idx * 5,
            message: m,
          })),
          has_more: true,
          next_cursor: "scan:3",
          stream_cursor: "10",
        });
      }
      return Response.json({
        items: [{ kind: "message", order_key: 1, recorded_at: 1, message: msg("m-never", "Should not prefetch past full view", 1) }],
        has_more: false,
        next_cursor: null,
        stream_cursor: "10",
      });
    }
    if (url.pathname.endsWith("/progress")) return Response.json({ context_id: ctxId, cursor: "1", observed_at: 100, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(url.pathname)) return Response.json({ context_id: ctxId, layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Sparse autofill", lifecycle: "open", revision: 1, cursor: "1", observed_at: 100, application_count: 0, responsible: null });
    return Response.json({});
  })));

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    // Part A: fills up to a filled view (> 600px) without scrolling, then stops before scan:3.
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner-fill", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Newest prompt"), untilObserved); });
    await act(async () => { container.querySelector<HTMLButtonElement>('[role="switch"]')?.click(); });
    await act(async () => {
      await vi.waitFor(() => expect(container.textContent).toContain("Filler message 0"), untilObserved);
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)); });
    expect(cursorsByContext.get("owner-fill")).toEqual([null, "scan:1", "scan:2"]);
    expect(container.textContent).not.toContain("Should not prefetch past full view");

    // Part B: stops cleanly at the end of history when all pages combined remain shorter than the viewport.
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner-short", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Newest prompt"), untilObserved); });
    await act(async () => { container.querySelector<HTMLButtonElement>('[role="switch"]')?.click(); });
    await act(async () => {
      await vi.waitFor(() => expect(container.textContent).toContain("Short history end"), untilObserved);
    });
    expect(cursorsByContext.get("owner-short")).toEqual([null, "short:1"]);
  } finally {
    offsetHeightSpy.mockRestore();
    clientHeightSpy.mockRestore();
    scrollHeightSpy.mockRestore();
    await act(async () => root.unmount());
    container.remove();
    client.clear();
  }
});

it("stops auto-filling sparse activity pages when the page is hidden or the conversation changes", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  class EventSourceStub { addEventListener() {} removeEventListener() {} close() {} }
  class InertIntersectionObserverStub { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("EventSource", EventSourceStub);
  vi.stubGlobal("IntersectionObserver", InertIntersectionObserverStub);

  const VIEWPORT_HEIGHT = 600;
  const offsetHeightSpy = vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(function (this: HTMLElement) {
    return this.hasAttribute("data-flow-item-key") ? 96 : 0;
  });
  const clientHeightSpy = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(function (this: HTMLElement) {
    return this.classList.contains("agent-thread-viewport") ? VIEWPORT_HEIGHT : 0;
  });
  const scrollHeightSpy = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) {
    if (!this.classList.contains("agent-thread-viewport")) return 0;
    const windowEl = this.querySelector<HTMLElement>(".chat-flow-window");
    const height = windowEl ? Number.parseInt(windowEl.style.height, 10) || 0 : 0;
    return Math.max(VIEWPORT_HEIGHT, height);
  });
  let visibilityState: DocumentVisibilityState = "visible";
  const visibilitySpy = vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibilityState);

  const msg = (id: string, text: string, createdAt: number) => ({
    channel: "channel",
    message_id: id,
    created_at: createdAt,
    data: { kind: "text", text },
    attachments: [],
    inference_inbox_deliveries: [],
    meta: {
      name: "message.text",
      origin: null,
      sender_endpoint_id: "operator",
      sender_name: "User",
      sender_is_user: true,
      sender_identity: { avatar_label: "U", display_name: "User", endpoint_id: "operator", endpoint_kind: "user", is_user: true },
    },
  });

  let releasePageTwoVis: (() => void) | null = null;
  let releasePageTwoSwitch: (() => void) | null = null;
  const cursorsByContext = new Map<string, (string | null)[]>();

  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    const ctxMatch = /\/contexts\/([^/]+)/.exec(url.pathname);
    const ctxId = ctxMatch?.[1] ?? "owner-vis";
    if (url.pathname.endsWith("/seen")) return Response.json({ channel_id: "channel", last_seen_info_message_id: null });
    if (url.pathname.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (url.pathname.endsWith("/messages")) {
      return Response.json({ messages: [msg(`m-top-${ctxId}`, `Head ${ctxId}`, 100)], has_more: false, next_cursor: null, stream_cursor: "10" });
    }
    if (url.pathname.endsWith("/activity")) {
      const cursor = url.searchParams.get("cursor");
      const list = cursorsByContext.get(ctxId) ?? [];
      list.push(cursor);
      cursorsByContext.set(ctxId, list);
      if (cursor === null) {
        return Response.json({
          items: [{ kind: "message", order_key: 100, recorded_at: 100, message: msg(`m-top-${ctxId}`, `Head ${ctxId}`, 100) }],
          has_more: true,
          next_cursor: "scan:1",
          stream_cursor: "10",
        });
      }
      if (cursor === "scan:1") {
        await new Promise<void>((resolve) => {
          if (ctxId === "owner-vis") releasePageTwoVis = resolve;
          else releasePageTwoSwitch = resolve;
        });
        return Response.json({
          items: [{ kind: "message", order_key: 80, recorded_at: 80, message: msg(`m-mid-${ctxId}`, `Page two ${ctxId}`, 80) }],
          has_more: true,
          next_cursor: "scan:2",
          stream_cursor: "10",
        });
      }
      return Response.json({
        items: [{ kind: "message", order_key: 60, recorded_at: 60, message: msg(`m-end-${ctxId}`, `Page three ${ctxId}`, 60) }],
        has_more: false,
        next_cursor: null,
        stream_cursor: "10",
      });
    }
    if (url.pathname.endsWith("/progress")) return Response.json({ context_id: ctxId, cursor: "1", observed_at: 100, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (/\/contexts\/[^/]+$/.test(url.pathname)) return Response.json({ context_id: ctxId, layer: "workspace", parent_context_id: null, title: "Workspace", instructions: "Stop test", lifecycle: "open", revision: 1, cursor: "1", observed_at: 100, application_count: 0, responsible: null });
    return Response.json({});
  })));

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    // Part A: hiding the page stops auto-fill after the in-flight page lands; becoming visible resumes it.
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner-vis", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Head owner-vis"), untilObserved); });
    await act(async () => { container.querySelector<HTMLButtonElement>('[role="switch"]')?.click(); });
    await act(async () => {
      await vi.waitFor(() => expect(cursorsByContext.get("owner-vis")).toEqual([null, "scan:1"]), untilObserved);
    });
    visibilityState = "hidden";
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      releasePageTwoVis?.();
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(container.textContent).toContain("Page two owner-vis");
    expect(cursorsByContext.get("owner-vis")).toEqual([null, "scan:1"]);

    visibilityState = "visible";
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await act(async () => {
      await vi.waitFor(() => expect(container.textContent).toContain("Page three owner-vis"), untilObserved);
    });
    expect(cursorsByContext.get("owner-vis")).toEqual([null, "scan:1", "scan:2"]);

    // Part B: switching conversations while a sparse page is in flight stops auto-fill for the old conversation.
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner-switch-a", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Head owner-switch-a"), untilObserved); });
    await act(async () => { container.querySelector<HTMLButtonElement>('[role="switch"]')?.click(); });
    await act(async () => {
      await vi.waitFor(() => expect(cursorsByContext.get("owner-switch-a")).toEqual([null, "scan:1"]), untilObserved);
    });
    await act(async () => root.render(<QueryClientProvider client={client}><WorkConversationRoute target={{ connectionId: "native", contextId: "owner-switch-b", inferenceId: null }} focus={null} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => {
      releasePageTwoSwitch?.();
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Head owner-switch-b"), untilObserved); });
    expect(cursorsByContext.get("owner-switch-a")).toEqual([null, "scan:1"]);
  } finally {
    visibilitySpy.mockRestore();
    offsetHeightSpy.mockRestore();
    clientHeightSpy.mockRestore();
    scrollHeightSpy.mockRestore();
    await act(async () => root.unmount());
    container.remove();
    client.clear();
  }
});
